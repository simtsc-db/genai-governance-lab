"""The one runner of the GenAI governance lab, shared by the shell (./lab, src/lib/lab_cli.py) and the Git folder
(the RUN notebook). Same actions, same validation, same safety rules on both paths:

  preflight       what `run` would do: a short table (will run / will SKIP and why / needs a manual step). Changes
                  nothing.
  run             idempotent and resumable. audit target: preflight -> audit -> results. lab target: preflight ->
                  personas -> setup -> persona tests -> collect -> audit -> results, then one evidence run scheduled
                  about 24 hours later. Finished steps are skipped; an unfinished suite is resumed. Changes
                  nothing unless confirmed: the shell prompt, or (RUN notebook) the preflight report shown by
                  the preflight cell of the same notebook session (run(shown=...), bound to its checksum).
  results         the latest suite, MISSING / PENDING spelled out, MANUAL tests with their instruction, the dashboard
                  link.
  evidence        lab target: run the evidence job now for the latest finished suite (the fallback when its
                  scheduled run didn't happen).
  uninstall-plan  what uninstall would remove (changes nothing).
  uninstall       export -> everything the lab created, incl. personas, schedule, dashboard, jobs, schemas.
                  Shell: plan, prompt, removal. UNINSTALL notebook: the plan cell, then the uninstall cell, which
                  removes only while the notebook's `confirm` widget (default false) is true, and only what
                  that plan showed.

Git folder: the notebooks (RUN, UNINSTALL, EVIDENCE; helpers in notebook_steps.py) have no target, catalog, prefix
or warehouse setting: detect_deployments() reads them from this bundle's deployment(s) by the current user
(/Workspace/Users/<me>/.bundle/genai-governance-lab/<target>: the bundle state plus the deployed audit job) and
git_folder_mismatches() cross-checks them against the Git folder's databricks.yml.
Every Runner is bound to ONE deployment root (bound_root: the notebook's detected root; the shell: the root ./lab
install recorded, else this user's default bundle root). find_deployment only confirms a deployment at that root; a
deployment, checkpoint, job or bundle folder of any other root is never chosen or removed (Stop, manual review).

Two bundle targets: `audit` (read-only checks, results schema, one job) and `lab` (sandbox + personas + every test).
Run modes: an audit install runs AUDIT; a lab install runs LAB (default) and AUDIT (run_mode AUDIT: only the
read-only checks, no personas), both into the same tables; each run is one row of the run register (suite_runs). Settings: catalog, prefix, the SQL warehouse (the required bundle variable
warehouse_id: the runner never picks compute, it uses exactly the deployed one) and, for the lab target, the account
ID. Optional endpoints are discovered or SKIP with a reason.

Rule: when ownership or state can't be proven, fail closed (stop, record unresolved, or list for manual review).

* Every input is validated with the strict patterns in checks.py before it reaches SQL, a URL or an API body.
* The deployment is identified from its own bundle state (state/resources.json or terraform.tfstate): the job
  <prefix>_audit, the lab schema catalog.<prefix>_genai_<target> and the IDs the bundle recorded. Its jobs must be
  the requested target's (a lab deployment has the sandbox jobs, an audit deployment has only the audit job).
* Identity store: two tables in the lab schema that THIS runner created (a creation record with the tables' UC IDs
  is kept in the deployment folder; a table that exists without it is never trusted). It is checked for effective,
  including inherited, write privileges before use. Receipts (identities the runner created, with creation proof)
  are kept apart from bindings (which identities the personas use now; created or provided).
  Records are bound to account ID, workspace ID, bundle target, deployment root and the lab names.
* Teardown deletes only what a receipt proves: an identity only if its live ID, displayName and (for service
  principals) applicationId all match; an ACL entry only if it is still exactly the entry recorded. "Gone" means a
  structured not-found (SDK NotFound / SCIM_404 / *_DOES_NOT_EXIST), never error text.
* Deployment generation: each deployment folder gets a generation ID (runner/generation.json, sealed, bound to the
  workspace, target, root, lab names and the deployed audit job) the first time run (both targets) or uninstall use
  it; personas and run note in it that they started. Teardown skips the export only with
  positive evidence that no suite ran (generation record and step log), else it stops.
* The runner records the protected results tables' absence before the first run, plain-creates them, then seals their
  UC table IDs before launching the first writer. Every writer gets those IDs and verifies them immediately before
  writing. Audit-target uninstall drops only exact ID matches, else manual review and stop.
  The identity store record, every receipt and every teardown checkpoint carry it. A redeploy after teardown is a new
  generation, so nothing recorded for an earlier one (in particular a 'complete' checkpoint) is ever reused for it.
* Teardown is resumable: a sealed checkpoint (sha256) with the generation, the verified export, the identity receipts
  and the phase states is kept in the deployment folder and in the caller's home folder (named by generation).
  Schemas are dropped only when empty.
* Persona jobs run as the persona service principals: run_as is set on the deployed jobs after the personas exist and
  re-asserted before every run (a redeploy resets it). A persona job that runs as anyone else fails; the runner
  records the SKIPs and stops, and the next run resumes that step and everything after it.
* The results dashboard is a bundle resource (resources/results.dashboard.yml) bound to warehouse_id. Its ID is part
  of the sealed bundle inventory; uninstall trashes it only if that ID is in the bundle state AND the sealed inventory
  and the dashboard still lives in the deployment folder. The evidence job's one-off schedule is recorded in the
  generation record and removed first.
* Nothing the runner changes happens before the preflight table was shown and confirmed.

Pure helpers are unit-tested in test_checks.py / test_runner.py; everything that calls Databricks takes the
WorkspaceClient, the table adapter and the file reader/writer as arguments, so it can be faked.
"""
from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import io
import json
import os
import posixpath
import re
import time
import uuid
from dataclasses import dataclass, field

from checks import (CATALOGUE_COLS, DEFAULT_PREFIX, GROUP_ROLES, RUN_MODES, PERSONA_GROUPS, PERSONAS, RESULTS_COLS,
                    RESULTS_TABLE_COLS, SETUP_STATUS_COLS, SUITE_RUNS_COLS, app_id, first_line, identity_marker,
                    group_identity_verdict, groups_named, is_marked, is_not_found, lab_names, load_catalogue, name, persona_identities, prefix_ok, principal, redact,
                    q, sealed_table_drop_decision, verify_sealed_table_id)
import inventory as inv

ACTIONS = ("preflight", "run", "results", "evidence", "uninstall-plan", "uninstall")
TARGETS = ("audit", "lab")
MODE_OF = {"audit": "audit", "lab": "demo"}        # the install's suite: what its audit job runs by default (controls.yml
                                                   # modes); a run's own suite is Config.run_suite, its mode suite_runs.mode
_ACCOUNT_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ACCOUNT_SCIM = "/api/2.0/account/scim/v2"          # account SCIM through the workspace-domain proxy
UC = "/api/2.1/unity-catalog"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
SP_USER_ROLE = "roles/servicePrincipal.user"
EXPORT_DIR = "genai_governance_lab_exports"         # in the caller's workspace home folder
RUNNER_DIR = "runner"                              # under the deployment root: store record + teardown checkpoint
RECEIPTS_T, BINDINGS_T, STEPS_T = "lab_identity_receipts", "lab_persona_bindings", "lab_runner_steps"
STORE_PROP, BINDING_PROP, KIND_PROP = "genai_governance_lab.store_id", "genai_governance_lab.binding_sha", \
    "genai_governance_lab.runner_table"
WRITE_PRIVS = {"MODIFY", "ALL_PRIVILEGES", "MANAGE"}
GUARD_MARK = "LAB_IDENTITY_GUARD"                  # 30_persona_probe raises with this when the identity is wrong
# Protected results tables written by setup/audit jobs and the runner. Every generation records their absence before
# its first writer and seals IDs after creation. In the lab target lab_teardown drops them from lab_manifest; the
# audit target has no teardown job, so the runner drops only exact recorded/live ID matches.
AUDIT_RESULT_TABLES = ("suite_runs", "test_catalogue", "test_results", "lab_setup_status", inv.DETAIL_TABLE)
AUDIT_RESULT_COLUMNS = {"suite_runs": SUITE_RUNS_COLS, "test_catalogue": CATALOGUE_COLS,
                        "test_results": RESULTS_TABLE_COLS, "lab_setup_status": SETUP_STATUS_COLS,
                        inv.DETAIL_TABLE: inv.DETAIL_TABLE_COLS}
# Protected tables added after the first release: a generation sealed before them gets them created and sealed on its
# next run, with the same create-once absence proof (absent before, plain CREATE TABLE, live ID sealed).
LATER_RESULT_TABLES = (inv.DETAIL_TABLE,)
GEN_FILE = "generation.json"                       # under <root>/runner: the deployment generation record
GEN_RE = re.compile(r"^gen-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
WAREHOUSE_ROLES = ("clinicians", "pii_readers", "outsiders")   # persona groups that get CAN_USE on the warehouse
EVIDENCE_DELAY_H = 24                              # audit logs and gateway usage arrive within about a day

# (key, default, label): the settings parse_config validates (shell: saved by ./lab install and the command line; Git
# folder: inferred from the deployment, see detect_deployments). No default points at a specific workspace, catalog,
# warehouse or identity. The two manual_* keys are an optional fallback for pre-provisioned personas. warehouse_id is
# not listed: it is always the deployment's (bundle variable warehouse_id, set before Deploy).
SETTING_KEYS = [
    ("action", "preflight", "action"),
    ("target", "lab", "target (the one you deployed)"),
    ("catalog", "", "catalog"),
    ("prefix", DEFAULT_PREFIX, "prefix"),
    ("account_id", "", "account_id (lab target)"),
    ("confirm", "no", "confirm (yes = make the changes preflight lists)"),
    ("manual_app_ids", "", "optional: existing persona app IDs clinician,pii_reader,outsider"),
    ("manual_groups", "", "optional: existing groups clinicians,pii_readers,all_facilities,outsiders"),
    ("run_mode", "", "run mode: blank = the install's own (lab install: LAB, audit install: AUDIT); AUDIT on a lab "
                     "install runs only the read-only workspace checks"),
]
DEFAULT_RUN_MODE = {"lab": "LAB", "audit": "AUDIT"}      # what `run` (RUN notebook) runs on each install
SETTINGS = ("catalog", "prefix", "warehouse_id", "account_id", "manual_app_ids", "manual_groups")
# Every bundle resource kind the sealed inventory covers: kind -> {resource key: the source file declaring it} (the
# source-counterpart check). Nothing the runner changes or deletes is trusted from the raw bundle state alone: its ID
# must also be in the SEALED inventory (sealed_key). lab_warehouse exists only with warehouse choice B; the lab-only
# keys only in the lab target.
_PERSONA_JOBS = "resources/lab/personas.yml"
BUNDLE_DECLARED = {"dashboards": {"lab_results": "resources/results.dashboard.yml"},
                   "sql_warehouses": {"lab_warehouse": "warehouse/lab_created.yml"},
                   "jobs": {"lab_audit": "resources/lab_audit.job.yml", "lab_setup": "resources/lab/lab_setup.job.yml",
                            "lab_teardown": "resources/lab/lab_teardown.job.yml",
                            "lab_evidence": "resources/lab/lab_evidence.job.yml", "lab_collect": _PERSONA_JOBS,
                            "lab_persona_clinician": _PERSONA_JOBS, "lab_persona_pii_reader": _PERSONA_JOBS,
                            "lab_persona_outsider": _PERSONA_JOBS},
                   "schemas": {"lab": "resources/lab.schema.yml", "lab_tools": "resources/lab/schemas.yml"},
                   "model_services": {"lab_chat": "resources/lab/lab_chat.model_service.yml"}}
INVENTORY_KINDS = tuple(BUNDLE_DECLARED)
LEGACY_KINDS = ("dashboards", "sql_warehouses")    # what an inventory sealed by the previous version covers
UPGRADE_NOTE = ("the bundle inventory was sealed by the previous version, which didn't cover jobs, schemas or the "
                "model service: those are UNPROVEN (a confirmation can't prove them; the bundle state may have been "
                "changed since). Redeploy to upgrade: `./lab install <target>` re-seals everything from its own "
                "verified deploy (docs/workspace-setup.md, 'Upgrading from a previous-version seal'). Until then run "
                "stops, and uninstall removes only what the old seal proves and leaves the rest for manual review")
# the bundle resource kind each uninstall resource stands for (runner_tables live in the lab schema)
LEFT = "left for manual review"                     # what a _destroy_* method returns for a resource it leaves
RESOURCE_KIND = {"model_service": "model_services", "dashboard": "dashboards", "sql_warehouse": "sql_warehouses",
                 "runner_tables": "schemas", "schema": "schemas", "job": "jobs"}
WAREHOUSE_CHOICES = {"existing": "warehouse/existing.yml", "created": "warehouse/lab_created.yml"}
JOB_WRITES = ("update", "reset", "run_now", "delete", "submit")   # Runner.job_write: the only callers of these

# Bounded waits (seconds) per job; persona jobs include two 65 s rate-limit pauses.
JOB_TIMEOUT = {"lab_setup": 3600, "lab_persona_clinician": 2700, "lab_persona_pii_reader": 2700,
               "lab_persona_outsider": 2700, "lab_collect": 1200, "lab_audit": 2700, "lab_evidence": 1800,
               "lab_teardown": 2700}
POLL_S = 20


class ConfigError(ValueError):
    pass


class Refused(Exception):
    """An identity step was refused (permission or policy): use the manual fallback."""

    def __init__(self, step: str, error: str):
        super().__init__(f"{step}: {error}")
        self.step, self.error = step, error


class Stop(Exception):
    """A clear, expected stop condition (message is shown to the user)."""


class NotConfirmed(Stop):
    """The preflight table wasn't confirmed: nothing was changed."""


class Unprotected(Stop):
    """The identity store can be written by others: its receipts are never trusted to delete anything."""


class PendingAccountAdmin(Stop):
    """Uninstall removed everything it could; some receipted service principals wait for an account admin."""


class NoDeployment(Stop):
    """No bundle deployment matches (as opposed to an ambiguous or inconsistent one): only then may teardown resume
    from a home-folder checkpoint."""


# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------
def lab_schema(prefix: str, target: str) -> str:
    """The lab schema of a target: <prefix>_genai_<target> (resources/lab.schema.yml)."""
    if target not in TARGETS:
        raise ValueError(f"target must be one of {', '.join(TARGETS)}")
    return f"{prefix_ok(prefix, 'prefix')}_genai_{target}"


@dataclass(frozen=True)
class Config:
    action: str
    target: str
    catalog: str
    prefix: str
    warehouse_id: str = ""          # shell: the warehouse ./lab install chose; must be the deployed one (blank: any)
    account_id: str = ""
    confirm: bool = False
    manual_app_ids: tuple = ()
    manual_groups: tuple = ()
    run_mode: str = ""              # AUDIT | LAB for run / preflight; blank = DEFAULT_RUN_MODE of the target

    @property
    def mode(self) -> str:
        return MODE_OF[self.target]

    @property
    def run_label(self) -> str:
        """The mode this run records and runs: AUDIT or LAB."""
        return self.run_mode or DEFAULT_RUN_MODE[self.target]

    @property
    def run_suite(self) -> str:
        """The controls.yml suite of this run: audit | demo."""
        return RUN_MODES[self.run_label]

    @property
    def schema(self) -> str:
        return lab_schema(self.prefix, self.target)

    @property
    def resource_prefix(self) -> str:
        return self.prefix

    @property
    def persona_prefix(self) -> str:
        return self.prefix

    @property
    def full_schema(self) -> str:
        return f"{self.catalog}.{self.schema}"

    @property
    def tools_schema(self) -> str:
        return f"{self.catalog}.{self.schema}_tools"


def _csv(v: str) -> list:
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def _fail(msg):
    raise ValueError(msg)


def parse_config(raw: dict) -> Config:
    """Validate every setting; raises ConfigError listing every problem at once."""
    g = {k: str(raw.get(k, d) if raw.get(k) is not None else d).strip() for k, d, _ in SETTING_KEYS}
    g["warehouse_id"] = str(raw.get("warehouse_id") or "").strip()      # shell only (saved by ./lab install)
    errors, out = [], {}

    def check(key, fn):
        try:
            out[key] = fn(g[key])
        except ValueError as e:
            errors.append(f"{key}: {e}")

    check("action", lambda v: v if v in ACTIONS else _fail(f"one of {', '.join(ACTIONS)}"))
    check("target", lambda v: v if v in TARGETS else _fail("audit or lab"))
    check("catalog", lambda v: name(v, "catalog") if v else _fail("required"))
    check("prefix", lambda v: prefix_ok(v, "prefix"))
    check("account_id", lambda v: v if not v or _ACCOUNT_RE.fullmatch(v) else
          _fail("the account ID is a lowercase UUID (Account console > your profile menu)"))
    check("warehouse_id", lambda v: name(v, "warehouse_id") if v else "")
    check("confirm", lambda v: v.lower() in ("yes", "y", "true") if v.lower() in ("yes", "y", "true", "no", "n",
                                                                                   "false", "") else _fail("yes or no"))
    check("manual_app_ids", lambda v: tuple(app_id(x).lower() for x in _csv(v)))
    check("manual_groups", lambda v: tuple(principal(x, "group") for x in _csv(v)))
    check("run_mode", lambda v: v.upper() if v.upper() in ("", *RUN_MODES) else _fail("AUDIT or LAB (or blank)"))
    if not errors:
        if out["target"] == "audit" and out["run_mode"] == "LAB":
            errors.append("run_mode: LAB runs need the lab install (the audit install runs AUDIT only)")
        if out["target"] == "audit" and (out["manual_app_ids"] or out["manual_groups"]):
            errors.append("manual_app_ids / manual_groups: the audit target has no personas")
        errors += manual_identity_errors(out["manual_app_ids"], out["manual_groups"])
    if errors:
        raise ConfigError("invalid settings:\n  " + "\n  ".join(errors))
    return Config(**out)


def manual_identity_errors(apps: tuple, groups: tuple) -> list:
    """Problems with the manual fallback widgets: counts, both-or-neither, and distinct values."""
    errs = []
    if apps and len(apps) != len(PERSONAS):
        errs.append("manual_app_ids: three application IDs: clinician,pii_reader,outsider")
    if groups and len(groups) != len(GROUP_ROLES):
        errs.append("manual_groups: four account groups: clinicians,pii_readers,all_facilities,outsiders")
    if bool(apps) != bool(groups):
        errs.append("manual_app_ids / manual_groups: give both, or neither")
    if len({a.lower() for a in apps}) != len(apps):
        errs.append("manual_app_ids: the three personas must be three different service principals")
    if len({g.lower() for g in groups}) != len(groups):
        errs.append("manual_groups: the four groups must be different groups")
    return errs


# --------------------------------------------------------------------------------------------
# Deployment discovery (from the bundle's own state)
# --------------------------------------------------------------------------------------------
@dataclass
class Deployment:
    root: str
    state_dir: str
    target: str
    jobs: dict = field(default_factory=dict)            # bundle resource key -> job ID
    dashboards: dict = field(default_factory=dict)      # key -> dashboard ID
    model_services: dict = field(default_factory=dict)  # key -> catalog.schema.name
    schemas: dict = field(default_factory=dict)         # key -> catalog.schema
    sql_warehouses: dict = field(default_factory=dict)  # key -> warehouse ID (only the lab's own, choice B)
    source_root: str | None = None                      # folder holding src/ (Git folder or bundle files)
    audit_mode: str | None = None                       # mode the deployed lab_audit job was given
    warehouse_id: str | None = None                     # the deployed lab_audit job's warehouse_id (bundle variable)
    display_timezone: str | None = None                 # the deployed lab_audit job's display_timezone (bundle var)

    @property
    def mode(self) -> str:
        return "demo" if "lab_setup" in self.jobs else "audit"

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("root", "state_dir", "target", "jobs", "dashboards", "model_services",
                                               "schemas", "sql_warehouses", "source_root", "audit_mode",
                                               "warehouse_id", "display_timezone")}


def parse_bundle_state(resources: dict | None = None, tfstate: dict | None = None) -> dict:
    """Resource IDs a bundle deployment recorded: {'jobs': {key: id}, 'dashboards', 'model_services', 'schemas'}.
    resources: state/resources.json (direct engine); tfstate: state/terraform.tfstate (terraform engine)."""
    out = {"jobs": {}, "dashboards": {}, "model_services": {}, "schemas": {}, "sql_warehouses": {}}
    if resources:
        for k, v in ((resources or {}).get("state") or {}).items():
            parts = k.split(".")
            if len(parts) == 3 and parts[0] == "resources" and parts[1] in out and isinstance(v, dict) and v.get("__id__"):
                out[parts[1]][parts[2]] = str(v["__id__"])
    elif tfstate:
        kinds = {"databricks_job": "jobs", "databricks_dashboard": "dashboards", "databricks_schema": "schemas",
                 "databricks_sql_endpoint": "sql_warehouses"}
        for r in tfstate.get("resources", []) or []:
            kind = kinds.get(r.get("type"))
            if kind and r.get("mode") == "managed":
                for inst in r.get("instances", []) or []:
                    rid = (inst.get("attributes") or {}).get("id")
                    if rid:
                        out[kind][r.get("name")] = str(rid)
    return out


def source_root_of(notebook_path: str | None) -> str | None:
    """'/Workspace/.../src/notebooks/20_audit_settings' -> '/Workspace/...' (the folder that holds src/)."""
    p = str(notebook_path or "")
    i = p.rfind("/src/notebooks/")
    if i <= 0:
        return None
    root = p[:i]
    return root if root.startswith("/Workspace") else "/Workspace" + root


def match_deployment(cfg: Config, job_id, state: dict) -> str | None:
    """None if this bundle state is the lab deployment for cfg (its audit job is job_id and its lab schema is
    catalog.schema), else the reason it isn't."""
    if state["jobs"].get("lab_audit") != str(job_id):
        return "its bundle state doesn't record this job as lab_audit"
    if state["schemas"].get("lab") != cfg.full_schema:
        return f"deployed for schema {state['schemas'].get('lab') or '(none)'}, not {cfg.full_schema}"
    return None


JOB_PARAM_MODE = "{{job.parameters.mode}}"


def deployed_task_mode(base_parameters: dict | None, job_parameters) -> str | None:
    """The suite a deployed audit job runs by default: its task's `mode` base parameter, or, where that is the job
    parameter reference (this version), the job parameter's deployed default (${bundle.target})."""
    v = str((base_parameters or {}).get("mode") or "")
    if v == JOB_PARAM_MODE:
        v = next((str(getattr(x, "default", "") or "") for x in (job_parameters or []) if getattr(x, "name", "") == "mode"),
                 "")
    return v or None


def suite_mode_of(value: str | None) -> str | None:
    """The suite a deployed audit job runs, from its `mode` base parameter (${bundle.target}: audit | lab)."""
    return {"audit": "audit", "lab": "demo", "demo": "demo"}.get(str(value or ""), value or None)


def check_target(cfg: Config, dep: Deployment):
    """The deployment must be a consistent deployment of the requested target: its jobs (sandbox jobs or only the
    audit job), the suite its audit job runs, and the bundle target it was deployed as. Uninstall follows the
    deployment's actual content (it removes whatever that deployment holds) but still needs a consistent one."""
    if dep.audit_mode and dep.audit_mode != dep.mode:
        raise Stop(f"inconsistent deployment at {dep.root}: its jobs are {'lab' if dep.mode == 'demo' else 'audit'}-"
                   f"target jobs but its audit job runs the {dep.audit_mode} suite; install it again")
    if cfg.action.startswith("uninstall"):
        return
    if dep.mode != cfg.mode or (dep.target in TARGETS and dep.target != cfg.target):
        got = dep.target if dep.target in TARGETS else ("lab" if dep.mode == "demo" else "audit")
        raise Stop(f"target={cfg.target}, but the deployment at {dep.root} is the {got} target. Use target={got}, "
                   f"or install the {cfg.target} target.")


def _kind(dep) -> str:
    k = getattr(dep, "kind", None)
    return str(getattr(k, "value", k) or "")


def same_root(a: str | None, b: str | None) -> bool:
    """Two deployment roots are the same folder (with or without the /Workspace prefix, trailing slash ignored)."""
    return bool(a) and bool(b) and ws_path(str(a)).rstrip("/") == ws_path(str(b)).rstrip("/")


def job_root(job) -> str | None:
    """The deployment root a bundle-deployed job belongs to (<root>/state/metadata.json in its deployment metadata),
    None if it wasn't deployed by a bundle."""
    dep = getattr(getattr(job, "settings", None), "deployment", None)
    path = getattr(dep, "metadata_file_path", None)
    if _kind(dep) != "BUNDLE" or not path:
        return None
    return posixpath.dirname(posixpath.dirname(str(path)))


def find_deployment(w, cfg: Config, read_text, root: str) -> Deployment:
    """The bundle deployment of this lab for cfg (catalog.schema, resource_prefix) AT `root`, the deployment root
    the caller is bound to (the Git-folder notebooks: the detected one; the shell: the one ./lab install recorded,
    else this user's default bundle root). The workspace-wide search by job name only confirms: a deployment at any
    other root is never chosen. If one exists and none at `root`, Stop (manual review), not NoDeployment, so no
    checkpoint recovery can start from it either."""
    if not root:
        raise Stop("no deployment root to bind to: manual review")
    audit = lab_names(cfg.resource_prefix)["jobs"]["lab_audit"]
    matches, notes = [], []
    for j in w.jobs.list(name=audit):
        full = w.jobs.get(j.job_id)
        dep = getattr(full.settings, "deployment", None)
        path = getattr(dep, "metadata_file_path", None)
        if _kind(dep) != "BUNDLE" or not path:
            notes.append(f"job {j.job_id}: not deployed by a bundle"); continue
        state_dir = posixpath.dirname(path)
        res = tf = None
        try:
            res = json.loads(read_text(state_dir + "/resources.json"))
        except Exception:  # noqa: BLE001 - try the other engine's state
            try:
                tf = json.loads(read_text(state_dir + "/terraform.tfstate"))
            except Exception as e:  # noqa: BLE001
                notes.append(f"job {j.job_id}: bundle state not readable ({first_line(e, 120)})"); continue
        st = parse_bundle_state(res, tf)
        why = match_deployment(cfg, j.job_id, st)
        if why:
            notes.append(f"job {j.job_id}: {why}"); continue
        try:
            target = (json.loads(read_text(path)).get("config") or {}).get("bundle", {}).get("target", "")
        except Exception:  # noqa: BLE001
            target = ""
        tasks = full.settings.tasks or []
        settings_task = next((t for t in tasks if t.task_key == "settings"), tasks[0] if tasks else None)
        nb = settings_task.notebook_task if settings_task else None
        wh = next((str(p.default or "") for p in (full.settings.parameters or []) if p.name == "warehouse_id"), "")
        tz = next((str(p.default or "") for p in (full.settings.parameters or []) if p.name == "display_timezone"), "")
        matches.append(Deployment(root=posixpath.dirname(state_dir), state_dir=state_dir, target=target,
                                  source_root=source_root_of(nb.notebook_path if nb else None),
                                  audit_mode=suite_mode_of(deployed_task_mode(nb.base_parameters if nb else None,
                                                                              full.settings.parameters)),
                                  warehouse_id=wh, display_timezone=tz or None, **st))
    foreign = [m for m in matches if not same_root(m.root, root)]
    matches = [m for m in matches if same_root(m.root, root)]
    if foreign:
        raise Stop(f"a deployment of {cfg.full_schema} / prefix {cfg.resource_prefix} exists at "
                   + ", ".join(m.root for m in foreign) + f", not at the deployment root this run is bound to ({root})"
                   + (" (which has one too)" if matches else " (which has none)") + ". Nothing there is used or "
                   "removed: manual review (remove the stale one, or use another prefix).")
    if not matches:
        raise NoDeployment(f"No installed {cfg.target} target of the lab found at {root} for {cfg.full_schema} with prefix "
                   f"'{cfg.prefix}' (looked for the job '{audit}'). Install it first: ./lab install {cfg.target} "
                   f"(shell), or Deploy the {cfg.target} target from the Git folder (docs/workspace-setup.md), with "
                   "the same catalog and prefix."
                   + ("\n  " + "\n  ".join(notes) if notes else ""))
    if len(matches) > 1:
        raise Stop(f"{len(matches)} deployments match {cfg.full_schema} / {cfg.resource_prefix}: "
                   + ", ".join(m.root for m in matches) + ". Remove the stale one first.")
    return matches[0]


def persona_jobs(w, dep: Deployment) -> dict:
    """{persona: job_id}, after checking each deployed persona job probes exactly that persona."""
    out = {}
    for p in PERSONAS:
        jid = dep.jobs.get(f"lab_persona_{p}")
        if not jid:
            raise Stop(f"the deployment has no lab_persona_{p} job (audit target?)")
        tasks = w.jobs.get(int(jid)).settings.tasks or []
        bp = (tasks[0].notebook_task.base_parameters or {}) if tasks and tasks[0].notebook_task else {}
        if bp.get("persona") != p:
            raise Stop(f"job {jid} (lab_persona_{p}) probes persona {bp.get('persona')!r}, not {p!r}")
        out[p] = int(jid)
    return out


# --------------------------------------------------------------------------------------------
# Git folder: the deployment the notebooks run against (no target / catalog / prefix / warehouse setting)
# --------------------------------------------------------------------------------------------
BUNDLE_NAME = "genai-governance-lab"               # databricks.yml bundle.name
NO_CHOICE = "none"                                 # the ambiguous-target dropdown's default: nothing chosen yet


class Ambiguous(Stop):
    """Both targets are deployed: the notebook asks which one (the only case with a target widget)."""


def bundle_root(user: str, target: str) -> str:
    """Where Deploy (and `databricks bundle deploy`) puts a target of this bundle for `user`: the default root_path
    ~/.bundle/<bundle name>/<target> (databricks.yml sets no workspace.root_path)."""
    if target not in TARGETS:
        raise ValueError(f"target must be one of {', '.join(TARGETS)}")
    if not user or "/" in user:
        raise Stop(f"can't place the bundle folder of user {user!r}")
    return f"/Workspace/Users/{user}/.bundle/{BUNDLE_NAME}/{target}"


@dataclass(frozen=True)
class Found:
    """One deployment of this bundle by the current user, as its bundle state and deployed audit job record it."""
    target: str
    root: str
    catalog: str = ""
    prefix: str = ""
    warehouse_id: str = ""        # the deployed lab_audit job's warehouse_id (the bundle variable)
    own_warehouse: str = ""       # the lab's own warehouse (choice B) in the bundle state, else ""
    source_root: str | None = None
    problem: str = ""             # why this deployment can't be used as it is ("" = consistent)

    def summary(self) -> str:
        return (f"target {self.target}, catalog {self.catalog}, prefix {self.prefix}, SQL warehouse "
                f"{self.warehouse_id or '(unknown)'}" + (" (the lab's own)" if self.own_warehouse and
                                                          self.own_warehouse == self.warehouse_id else ""))


def found_from_state(target: str, root: str, state: dict, audit_job) -> Found:
    """Pure: the settings a deployment was made with, from its parsed bundle state (parse_bundle_state) and the
    settings of its deployed lab_audit job (None: the job is gone or not readable). The lab schema's name in the
    state gives catalog and prefix (<catalog>.<prefix>_genai_<target>); the job's own parameters must agree."""
    def bad(why, **kw):
        return Found(target=target, root=root, problem=why, **kw)
    full = str((state.get("schemas") or {}).get("lab") or "")
    cat, _, sch = full.partition(".")
    suffix = f"_genai_{target}"
    if not cat or not sch.endswith(suffix):
        return bad(f"its bundle state has no lab schema <catalog>.<prefix>{suffix} (found {full or 'none'})")
    pfx = sch[:-len(suffix)]
    try:
        name(cat, "catalog")
        prefix_ok(pfx, "prefix")
    except ValueError as e:
        return bad(f"its lab schema {full!r} is not one this lab deploys ({e})")
    own = str((state.get("sql_warehouses") or {}).get("lab_warehouse") or "")
    base = dict(catalog=cat, prefix=pfx, own_warehouse=own)
    if not (state.get("jobs") or {}).get("lab_audit"):
        return bad("its bundle state has no lab_audit job", **base)
    if audit_job is None:
        return bad(f"its audit job {state['jobs']['lab_audit']} is gone or not readable (a partly removed "
                   "deployment?)", **base)
    st = getattr(audit_job, "settings", None)
    tasks = getattr(st, "tasks", None) or []
    task = next((t for t in tasks if getattr(t, "task_key", "") == "settings"), tasks[0] if tasks else None)
    nb = getattr(task, "notebook_task", None)
    bp = (getattr(nb, "base_parameters", None) or {}) if nb else {}
    wh = next((str(getattr(x, "default", "") or "") for x in (getattr(st, "parameters", None) or [])
               if getattr(x, "name", "") == "warehouse_id"), "")
    base["source_root"] = source_root_of(getattr(nb, "notebook_path", None) if nb else None)
    if bp.get("catalog") != cat or bp.get("schema") != sch:
        return bad(f"its audit job runs for {bp.get('catalog')}.{bp.get('schema')}, the bundle state says {full}",
                   warehouse_id=wh, **base)
    dmode = deployed_task_mode(bp, getattr(st, "parameters", None))
    if suite_mode_of(dmode) != MODE_OF[target]:
        return bad(f"its audit job runs the {dmode} suite, not the {target} target's", warehouse_id=wh, **base)
    if not wh:
        return bad("its audit job has no warehouse_id (deployed without a SQL warehouse choice)", **base)
    try:
        name(wh, "warehouse_id")
    except ValueError as e:
        return bad(f"its warehouse_id is invalid ({e})", **base)
    return Found(target=target, root=root, warehouse_id=wh, **base)


def detect_deployments(user: str, read_optional, get_job) -> list:
    """[Found] for every target of this bundle that `user` deployed: read_optional(path) -> text | None (None only
    for a proven absence); get_job(job_id) -> the job, or None if it is gone. A target folder without bundle state
    is not a deployment (an uninstalled one leaves at most the empty parent folder)."""
    out = []
    for t in TARGETS:
        root = bundle_root(user, t)
        res = read_optional(f"{root}/state/resources.json")
        tf = None if res is not None else read_optional(f"{root}/state/terraform.tfstate")
        if res is None and tf is None:
            continue
        try:
            st = parse_bundle_state(json.loads(res) if res is not None else None,
                                    json.loads(tf) if tf is not None else None)
        except (TypeError, ValueError, AttributeError):
            out.append(Found(target=t, root=root, problem="its bundle state is not valid JSON"))
            continue
        jid = (st.get("jobs") or {}).get("lab_audit")
        out.append(found_from_state(t, root, st, get_job(jid) if jid else None))
    return out


def choose_deployment(found: list, choice: str = "", allow_partial: bool = False) -> Found:
    """Pure: the deployment the notebook uses. None -> NoDeployment ('Deploy first'). One -> it. Both targets ->
    Ambiguous until `choice` names one. A deployment with a problem stops (allow_partial: the UNINSTALL notebook may
    still remove a partly removed one whose catalog and prefix are known)."""
    if not found:
        raise NoDeployment("No deployment of this lab found for you. Deploy first: in this Git folder set catalog / "
                           "prefix and the SQL warehouse choice in databricks.yml, then Deploy (target audit or lab; "
                           "docs/workspace-setup.md). Then run this notebook again.")
    choice = "" if choice in ("", NO_CHOICE) else choice
    if choice and choice not in TARGETS:
        raise Stop(f"target {choice!r}: audit or lab")
    if len(found) > 1 and not choice:
        raise Ambiguous("Both targets are deployed (" + "; ".join(f.summary() for f in found) + "). Choose one in "
                        "the 'target' widget at the top of this notebook, then run the notebook again.")
    pick = [f for f in found if f.target == choice] if choice else found
    if not pick:
        raise Stop(f"target {choice} is not deployed; deployed: {', '.join(f.target for f in found)}")
    f = pick[0]
    if f.problem and not (allow_partial and f.catalog and f.prefix):
        raise Stop(f"the {f.target} deployment at {f.root} can't be used: {f.problem}. Deploy it again from this Git "
                   "folder (or remove it with the UNINSTALL notebook).")
    return f


def git_folder_settings(source_dir: str, target: str) -> dict:
    """What the Git folder's databricks.yml (plus warehouse/existing.yml) says a Deploy of `target` uses:
    {catalog, prefix, choice: 'existing' | 'created' | 'both' | None, existing_id}. Target-level variable overrides
    win over the defaults, as in the bundle."""
    import yaml

    def load(rel):
        try:
            with open(os.path.join(source_dir, rel)) as f:
                return yaml.safe_load(f) or {}
        except (OSError, ValueError):
            return {}
    b = load("databricks.yml")
    var = b.get("variables") or {}
    tvar = (((b.get("targets") or {}).get(target) or {}).get("variables") or {})

    def value(k, extra=None):
        if k in tvar:
            v = tvar[k]
            return str((v.get("default") if isinstance(v, dict) else v) or "")
        for src in (var, extra or {}):
            v = src.get(k)
            if isinstance(v, dict) and v.get("default") is not None:
                return str(v["default"])
        return ""
    found = tracked_warehouse_choices(source_dir)
    choice = "both" if len(found) > 1 else (found[0] if found else None)
    existing = (load(WAREHOUSE_CHOICES["existing"]).get("variables") or {}) if choice == "existing" else {}
    return {"catalog": value("catalog"), "prefix": value("prefix"), "choice": choice,
            "existing_id": value("warehouse_id", existing) if choice == "existing" else ""}


def git_folder_mismatches(f: Found, yml: dict) -> list:
    """Pure: where the Git folder's databricks.yml and the deployment disagree ([] = they match)."""
    out = []
    for k in ("catalog", "prefix"):
        if yml.get(k) != getattr(f, k):
            out.append(f"{k}: databricks.yml says {yml.get(k) or '(empty)'!r}, the deployment has {getattr(f, k)!r}")
    ch = yml.get("choice")
    if ch is None:
        out.append("SQL warehouse: databricks.yml enables no warehouse choice (uncomment one `- warehouse/...` "
                   "include line)")
    elif ch == "both":
        out.append("SQL warehouse: databricks.yml enables both warehouse choices (keep exactly one)")
    elif ch == "existing":
        if f.own_warehouse:
            wid = yml.get("existing_id") or "no ID set"
            out.append(f"SQL warehouse: databricks.yml chooses an existing warehouse ({wid}), the deployment uses "
                       f"the lab's own warehouse {f.own_warehouse}")
        elif yml.get("existing_id") != f.warehouse_id:
            out.append(f"SQL warehouse: warehouse/existing.yml says {yml.get('existing_id') or '(no ID)'!r}, the "
                       f"deployment uses {f.warehouse_id!r}")
    elif ch == "created" and not (f.own_warehouse and f.own_warehouse == f.warehouse_id):
        out.append(f"SQL warehouse: databricks.yml chooses the lab's own warehouse (warehouse/lab_created.yml), the "
                   f"deployment uses the existing warehouse {f.warehouse_id or '(none)'}")
    return out


def account_from_record(text: str | None) -> str:
    """The account ID an earlier run bound its identity store to (runner/identity_store.json: a sealed record whose
    binding starts with the account ID); '' if there is none or it doesn't verify."""
    if not text:
        return ""
    try:
        acc = str(unseal(text, "identity store record").get("binding") or "").split("|", 1)[0]
    except Stop:
        return ""
    return acc if _ACCOUNT_RE.fullmatch(acc) else ""


def account_from_rows(rows: list) -> str:
    """The single account ID in system.access.workspaces_latest rows for this workspace ('' if not exactly one)."""
    ids = {str(r.get("account_id") or "") for r in rows or []}
    return ids.pop() if len(ids) == 1 and _ACCOUNT_RE.fullmatch(next(iter(ids))) else ""


def infer_account_id(config_value: str, record_text: str | None, query_rows) -> tuple:
    """(account ID, where it came from) or ('', why not), first match wins: the SDK configuration, the identity
    store record of an earlier run of this deployment, the system table system.access.workspaces_latest
    (query_rows() -> rows; any error = not available). Never guessed."""
    v = str(config_value or "").strip()
    if _ACCOUNT_RE.fullmatch(v):
        return v, "the workspace client configuration"
    v = account_from_record(record_text)
    if v:
        return v, "the identity store record of an earlier run"
    try:
        v = account_from_rows(query_rows())
    except Exception as e:  # noqa: BLE001 - the system table is optional
        return "", f"not in the client configuration or an earlier run; system.access.workspaces_latest: " \
                   f"{first_line(e, 100)}"
    if v:
        return v, "system.access.workspaces_latest"
    return "", "not in the client configuration, an earlier run or system.access.workspaces_latest"


# --------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------
_DENIED = ("permission", "not authorized", "unauthorized", "forbidden", "403", "permission_denied", "only admins",
           "is not an admin", "not allowed")


def is_denied(e) -> bool:
    """Used only to choose the manual fallback (the safe direction), so message text is acceptable here."""
    return type(e).__name__ in ("PermissionDenied", "Unauthenticated") or \
        str(getattr(e, "error_code", "") or "").upper() in ("PERMISSION_DENIED", "SCIM_403") or \
        any(k in str(e).lower() for k in _DENIED)


def retry(fn, tries: int = 8, sleep_s: float = 5.0, ok=lambda v: True, sleep=time.sleep):
    """Retry fn() until it returns a value for which ok(value) is true (eventual consistency). Returns the last
    value (or raises the last error)."""
    last_err, v = None, None
    for i in range(tries):
        try:
            v = fn()
            if ok(v):
                return v
            last_err = None
        except Exception as e:  # noqa: BLE001 - retried, re-raised at the end
            last_err = e
        if i < tries - 1:
            sleep(sleep_s)
    if last_err is not None:
        raise last_err
    return v


def ws_path(p: str) -> str:
    """Workspace API path (without the /Workspace FUSE prefix)."""
    return p[len("/Workspace"):] if p.startswith("/Workspace/") else p


def now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def new_suite_id() -> str:
    return f"suite-{now():%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --------------------------------------------------------------------------------------------
# Bindings, sealed documents, ownership decisions (pure)
# --------------------------------------------------------------------------------------------
def make_binding(account_id: str, workspace_id: str, target: str, root: str, cfg: Config, mode: str = "demo") -> str:
    """What every record (identity receipts, checkpoints) is bound to: account, workspace, bundle target, deployment
    root, lab names. A demo deployment needs the account ID (its identities are account identities). An audit-only
    deployment has no identities, so it is bound to workspace, target, root and lab names only (the account ID, if
    given, is ignored; the generation is checked separately)."""
    if mode == "audit":
        account_id = "audit-only"
    for v, what in ((account_id, "account_id"), (workspace_id, "workspace_id"), (target, "target"), (root, "root")):
        if not v:
            raise Stop(f"can't bind the lab's records: {what} is unknown")
    return "|".join([account_id, str(workspace_id), target, root, cfg.full_schema, cfg.resource_prefix,
                     cfg.persona_prefix])


def binding_slug(workspace_id: str, cfg: Config) -> str:
    """Stable file-name key for this lab that needs neither the deployment nor the account ID (used to find a
    checkpoint after the deployment's jobs are gone; the full binding inside the checkpoint is checked on load)."""
    return sha256("|".join([str(workspace_id), cfg.full_schema, cfg.resource_prefix, cfg.persona_prefix]))[:16]


def new_generation_id() -> str:
    return f"gen-{now():%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"


def deployment_key(workspace_id: str, target: str, root: str, cfg: Config) -> str:
    """What a generation record is bound to (no account ID needed, so audit-only deployments get one too)."""
    return "|".join([str(workspace_id), target, root, cfg.full_schema, cfg.resource_prefix, cfg.persona_prefix])


def checkpoint_file(slug: str, generation: str) -> str:
    """Home-folder checkpoint name: one per binding AND generation."""
    if not GEN_RE.fullmatch(generation or ""):
        raise Stop(f"invalid deployment generation {generation!r}")
    return f"teardown-checkpoint-{slug}-{generation}.json"


def checkpoint_reusable(cp: dict | None, binding: str, generation: str | None) -> str | None:
    """None if checkpoint cp may be reused for this binding and live generation, else why not (pure)."""
    if cp is None:
        return None
    if cp.get("binding") != binding:
        return "it belongs to another binding"
    if not generation or cp.get("generation") != generation:
        return (f"it belongs to deployment generation {cp.get('generation') or '(none: written before generations)'}, "
                f"the live deployment is {generation or '(no generation yet)'}")
    if cp.get("complete"):
        return "it is marked complete although this deployment generation is still live"
    return None


def seal(doc: dict) -> str:
    """JSON with an embedded sha256 over the canonical content."""
    body = {k: v for k, v in doc.items() if k != "sha256"}
    return json.dumps({**body, "sha256": sha256(json.dumps(body, sort_keys=True, default=str))}, indent=1,
                      sort_keys=True, default=str)


def unseal(text: str, what: str) -> dict:
    """Parse a sealed document; Stop if it doesn't verify (fail closed)."""
    try:
        d = json.loads(text)
    except (TypeError, ValueError):
        raise Stop(f"{what} is not valid JSON: not trusted")
    want = d.pop("sha256", None) if isinstance(d, dict) else None
    if not want or sha256(json.dumps(d, sort_keys=True, default=str)) != want:
        raise Stop(f"{what} doesn't match its checksum: not trusted (inspect it, then remove it to start over)")
    return d


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


OWNER_LOOKUPS = (("user", "Users", "userName"), ("service_principal", "ServicePrincipals", "applicationId"),
                 ("group", "Groups", "displayName"))
WORKSPACE_SCIM = "/api/2.0/preview/scim/v2"


def resolve_owner(w, owner: str) -> tuple:
    """('user' | 'service_principal', None) only if the Unity Catalog owner name is unambiguous: exactly one user
    (userName) or exactly one service principal (applicationId) has it, and NO group (displayName) has it, in the
    workspace's and the account's SCIM. Never inferred from how the name is spelled. Anything else -> (None, why):
    a group, a name several identities share, a name nothing resolves to, or a lookup that failed."""
    try:
        principal(owner, "catalog owner")          # validated before it goes into a SCIM filter
    except ValueError:
        return None, f"the owner {owner!r} is not a valid principal name"
    hits = {kind: set() for kind, _, _ in OWNER_LOOKUPS}
    for kind, path, key in OWNER_LOOKUPS:
        for base in (WORKSPACE_SCIM, ACCOUNT_SCIM):
            try:
                r = w.api_client.do("GET", f"{base}/{path}", query={"filter": f'{key} eq "{owner}"'}) or {}
            except Exception as e:  # noqa: BLE001 - unresolvable: refused
                return None, f"the owner {owner} can't be resolved ({kind} lookup failed: {first_line(e, 100)})"
            hits[kind] |= {str(x.get("id") or x.get(key)) for x in (r.get("Resources") or [])
                           if str(x.get(key) or "").lower() == owner.lower()}
    if hits["group"]:
        return None, f"the owner {owner} is (or shares its name with) a group: every member of it could write"
    n = len(hits["user"]) + len(hits["service_principal"])
    if n != 1:
        return None, (f"the owner {owner} doesn't resolve to exactly one user or service principal "
                      f"({len(hits['user'])} user(s), {len(hits['service_principal'])} service principal(s))")
    return ("user" if hits["user"] else "service_principal"), None


def unexpected_writers(effective: dict, allowed: set) -> list:
    """Principals other than `allowed` with an effective (direct or inherited) write privilege, from the UC
    effective-permissions response."""
    out = []
    for a in (effective or {}).get("privilege_assignments", []) or []:
        p = a.get("principal")
        for pr in a.get("privileges", []) or []:
            priv = str(pr.get("privilege") or "").upper()
            if priv in WRITE_PRIVS and p not in allowed:
                src = pr.get("inherited_from_name")
                out.append(f"{p}: {priv}" + (f" (inherited from {str(pr.get('inherited_from_type', '')).lower()} "
                                             f"{src})" if src else ""))
    return out


def receipt_proof_ok(rec: dict) -> bool:
    """A receipt is valid proof only if it says the name was absent before this runner created it, with the marker."""
    try:
        p = json.loads(rec.get("proof") or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(p, dict) or p.get("confirmed_absent_before") is not True:
        return False
    if rec.get("kind") == "acl":
        level = acl_level(rec)
        return level in ACL_LEVELS and p.get("before") == [] and p.get("after") == [level]
    return p.get("marker") == identity_marker(rec.get("display_name") or "")


# ACL entries the runner adds, each with a before/after receipt: CAN_READ for a persona service principal on the
# notebooks' folder, CAN_USE for a persona group on the run's SQL warehouse.
ACL_LEVELS = ("CAN_READ", "CAN_USE")
# Receipt states uninstall still has to resolve (an earlier attempt may have left them unresolved or pending).
OPEN_RECEIPT_STATES = ("active", "unresolved", "pending_account_admin")
PRINCIPAL_FIELD = {"service_principal": "service_principal_name", "group": "group_name"}


def _proof(rec: dict) -> dict:
    try:
        p = json.loads(rec.get("proof") or "{}")
    except (TypeError, ValueError):
        return {}
    return p if isinstance(p, dict) else {}


def acl_level(rec: dict) -> str:
    """The level an ACL receipt records (receipts written before CAN_USE existed are CAN_READ)."""
    return str(_proof(rec).get("level") or "CAN_READ")


def acl_principal(rec: dict) -> tuple:
    """(principal type, name) of an ACL receipt: a service principal (application ID) or a group (display name)."""
    p = _proof(rec)
    ptype = p.get("principal_type") or "service_principal"
    who = p.get("principal") if ptype == "group" else rec.get("application_id")
    return ptype, str(who or "")


def direct_levels(acl: list, ptype: str, who: str) -> list:
    """Direct (non-inherited) levels of one principal in an access control list."""
    field_ = PRINCIPAL_FIELD[ptype]
    return [getattr(p.permission_level, "value", str(p.permission_level)) for a in acl
            if getattr(a, field_, None) == who for p in (a.all_permissions or []) if not p.inherited]


def decide_identity(found: list, receipt: dict | None, display_name: str) -> tuple:
    """What to do with one persona identity BEFORE anything is created.
    found    account identities with exactly this display name (account SCIM, filtered by displayName)
    receipt  this binding's creation receipt for the role, or None
    -> ('create', None) | ('reuse', identity) | ('refuse', reason)"""
    if len(found) > 1:
        return "refuse", f"{len(found)} identities are named {display_name}; resolve by hand"
    if not found:
        return "create", None
    f = found[0]
    if receipt and str(receipt.get("scim_id")) == str(f.get("id")) and receipt_proof_ok(receipt) \
            and (receipt.get("kind") != "service_principal" or receipt.get("application_id") == f.get("applicationId")):
        return "reuse", f
    if is_marked(display_name, f.get("externalId")):
        # created by a lab (another deployment or the CLI bootstrap): usable, but never deleted by this binding
        return "reuse", {**f, "_origin": "marked"}
    return "refuse", (f"{display_name} already exists and this lab has no receipt for it (no marker visible); "
                      "it is never adopted. Use another persona_prefix, or the manual fallback")


def identity_teardown_action(rec: dict, live) -> tuple:
    """Decide one identity receipt at teardown. live: the account identity (dict), None after a STRUCTURED 404, or
    {'error': ...} for anything else. -> ('delete' | 'gone' | 'unresolved', reason). Only an exact match is deleted."""
    if not receipt_proof_ok(rec):
        return "unresolved", "receipt has no valid creation proof"
    if live is None:
        return "gone", "already gone (structured 404)"
    if not isinstance(live, dict) or "error" in live:
        return "unresolved", f"couldn't read it: {(live or {}).get('error') if isinstance(live, dict) else live}"
    if str(live.get("id")) != str(rec.get("scim_id")):
        return "unresolved", "live ID differs from the receipt"
    if live.get("displayName") != rec.get("display_name"):
        return "unresolved", f"displayName is now {live.get('displayName')!r}, receipt says {rec.get('display_name')!r}"
    ext = live.get("externalId")
    if ext is not None and ext != identity_marker(rec.get("display_name") or ""):
        return "unresolved", f"externalId {ext!r} is not the lab marker"
    if rec.get("kind") == "service_principal":
        if not live.get("applicationId"):
            return "unresolved", "live applicationId not readable: can't match the receipt"
        if live.get("applicationId") != rec.get("application_id"):
            return "unresolved", "live applicationId differs from the receipt"
    return "delete", "receipt with creation proof; live ID, displayName" + \
        (" and applicationId" if rec.get("kind") == "service_principal" else "") + " match"


def acl_teardown_action(rec: dict, live_levels) -> tuple:
    """The entry the runner added (CAN_READ / CAN_USE). live_levels: the principal's direct (non-inherited) levels on
    the object now, or None after a structured 404 for the object. -> ('remove' | 'gone' | 'unresolved', reason)"""
    if not receipt_proof_ok(rec):
        return "unresolved", "ACL receipt has no before/after proof"
    want = acl_level(rec)
    if live_levels is None:
        return "gone", "object gone (structured 404)"
    levels = sorted(live_levels)
    if not levels:
        return "gone", "entry already removed"
    if levels == [want]:
        return "remove", f"live entry is exactly the recorded {want}"
    return "unresolved", f"live entry is now {levels}, not the recorded {want}: manual review"


def receipted_acl(receipts: list, role: str, principal_id) -> dict | None:
    """ANY ACL receipt, in any state, for this entry's key: object|ID|role and the principal's immutable ID (group SCIM
    ID or application ID). This is exactly the key IdentityStore.add_receipt refuses a second receipt for, so a grant
    is only ever chosen when its receipt can be written. None if there is none."""
    for r in receipts:
        if r.get("kind") == "acl" and r.get("role") == role and str(r.get("scim_id")) == str(principal_id):
            return r
    return None


def acl_grant_action(receipt: dict | None, live_levels: list, level: str) -> tuple:
    """What a run does with one ACL entry it needs, decided BEFORE any permission is written. receipt: receipted_acl()
    for this entry's key (any state), or None; live_levels: the principal's direct (non-inherited) levels now.
    -> ('grant' | 'restore' | 'present' | 'keep' | 'stop', why)
       grant    no receipt, no entry: add it with a new receipt
       restore  active receipt of this level with valid proof, no entry (a bundle redeploy rewrote the ACL): add it
                again, keep the receipt (no second one)
       present  active receipt, entry exactly at the recorded level: nothing to do
       keep     no receipt, an entry exists: not the lab's, never adopted or changed
       stop     a receipt that isn't active (deleted, unresolved, pending removal: an uninstall decided it), whose
                level or proof doesn't match, or an entry at another level: nothing is written, manual review.
                The store defines no re-activation of a receipt, so none is attempted."""
    levels = sorted(live_levels or [])
    if receipt is None:
        return ("keep", "an entry the lab didn't add: kept as it is, not recorded") if levels else \
            ("grant", "absent: added with a receipt")
    state = str(receipt.get("state") or "")
    if state != "active":
        return "stop", (f"its receipt is {state or 'without a state'} ({receipt.get('note') or 'no note'}), not active: "
                        "not granted again (a second receipt is refused); finish the uninstall or resolve by hand")
    if acl_level(receipt) != level or not receipt_proof_ok(receipt):
        return "stop", (f"its receipt records {acl_level(receipt)}"
                        f"{'' if receipt_proof_ok(receipt) else ' without valid before/after proof'}, not a provable "
                        f"{level}: not granted, manual review")
    if not levels:
        return "restore", f"receipted {level} entry removed by a redeploy: restored, the receipt kept"
    if levels == [level]:
        return "present", f"receipted {level} entry present"
    return "stop", f"the receipted {level} entry is now {levels}: not the lab's to change, manual review"


def is_git_folder_status(info: dict) -> bool:
    """A workspace get-status response (JSON) of a Git folder: REPO, or DIRECTORY with is_git_folder true."""
    t = str((info or {}).get("object_type") or "")
    return bool((info or {}).get("object_id")) and (t == "REPO" or (t == "DIRECTORY" and info.get("is_git_folder") is True))


def manual_steps(cfg: Config, me: str, failed: str = "") -> str:
    """Exact console steps for the manual fallback (no account-level automation)."""
    ids = persona_identities(cfg.persona_prefix)
    sp, gr = ids["service_principals"], ids["groups"]
    lines = [f"Automated persona setup stopped{(' at: ' + failed) if failed else ''}.",
             "Manual fallback (an account admin, or your identity team through the IdP / SCIM):",
             "1. Account console > User management > Service principals: create three service principals",
             f"     {sp['clinician']}, {sp['pii_reader']}, {sp['outsider']}",
             "2. Account console > User management > Groups: create four ACCOUNT groups",
             f"     {gr['clinicians']}, {gr['pii_readers']}, {gr['all_facilities']}, {gr['outsiders']}",
             f"3. Members: {sp['clinician']} -> {gr['clinicians']}; {sp['pii_reader']} -> {gr['pii_readers']} and "
             f"{gr['all_facilities']}; {sp['outsider']} -> {gr['outsiders']}",
             "4. Account console > Workspaces > <this workspace> > Permissions: add the 3 service principals and 4 groups as User",
             "5. Workspace settings > Identity and access > Service principals: give each 'Workspace access' and "
             "'Databricks SQL access'",
             f"6. Each service principal > Permissions: grant 'Service principal: User' to {me} (needed to set run_as)",
             "7. Run again with the two optional settings (RUN notebook: the manual_* widgets, or ./lab install lab "
             "--manual-app-ids ... --manual-groups ...)",
             "     manual_app_ids = <clinician app ID>,<pii_reader app ID>,<outsider app ID>",
             f"     manual_groups  = {gr['clinicians']},{gr['pii_readers']},{gr['all_facilities']},{gr['outsiders']}",
             "   Identities given this way are bound as 'provided' and never deleted by teardown. Receipts of identities",
             "   the runner created earlier are kept, so teardown still removes those."]
    return "\n".join(lines)


# Preflight checklist (docs/workspace-setup.md, 'Before you start'); preflight verifies 4 and 5.
CHECKLIST = [
    (1, "Who provisions identities into the Databricks account (account-level SCIM from your IdP, automatic "
        "identity management, or workspace-level SCIM)?"),
    (2, "Will the IdP connector, Terraform or any clean-up job leave alone service principals and groups it didn't "
        "create (no 'remove unmanaged' or drift deletion)?"),
    (3, "Does policy allow workspace admins to create account service principals and groups in this workspace? If "
        "not, use the pre-provisioned path (manual_app_ids / manual_groups)."),
    (4, "Is the person running the lab a workspace admin? (Without it every identity step returns 403.)"),
    (5, "restrict_workspace_admins setting, and any naming convention or reserved prefix for groups (use a "
        "distinctive persona_prefix)."),
    (6, "Are lab identities allowed in this account at all, or only in a sandbox workspace, and what should "
        "teardown remove?"),
]


def restrict_admins_note(value: str | None) -> str:
    v = (value or "").upper()
    if not v:
        return "couldn't read restrict_workspace_admins: confirm manually"
    if v in ("ALLOW_ALL", "STATUS_UNSPECIFIED"):
        return f"restrict_workspace_admins = {v}: no restriction"
    if v == "RESTRICT_TOKENS_AND_JOB_RUN_AS":
        return (f"restrict_workspace_admins = {v}: supported (the lab grants you the Service Principal User role on "
                "each persona before it sets run_as)")
    return f"restrict_workspace_admins = {v}: unrecognised value, confirm manually"


# --------------------------------------------------------------------------------------------
# Run plan and resumable steps
# --------------------------------------------------------------------------------------------
def run_plan(mode: str) -> list:
    """[(step, job resource key)] in order. Every step depends on all steps before it."""
    if mode == "audit":
        return [("audit", "lab_audit")]
    return [("setup", "lab_setup"), *((f"persona_{p}", f"lab_persona_{p}") for p in PERSONAS),
            ("collect", "lab_collect"), ("audit", "lab_audit")]


def pending_steps(plan: list, done: set) -> list:
    """Resume from the first step that didn't succeed, and rerun everything after it (collect and audit depend on
    every persona step, so they rerun after any upstream retry)."""
    for i, (step, _) in enumerate(plan):
        if step not in done:
            return plan[i:]
    return []


def job_parameters(defined: set, values: dict) -> dict:
    """Only parameters the deployed job defines, and only non-empty values (empty = keep the job's default)."""
    return {k: str(v) for k, v in values.items() if k in defined and v is not None and str(v) != ""}


def list_param(widget: tuple, deployed_default: str, inferred: str) -> str | None:
    """approved_builders / cleartext_groups: an explicit widget value wins; a blank widget never overrides an allowlist
    the deployment already configured; only when nothing is configured anywhere is the persona group inferred."""
    if widget:
        return ",".join(widget)
    if str(deployed_default or "").strip():
        return None
    return inferred or None


def latest_states(rows: list) -> dict:
    """{step: state} from step-log rows (dicts with step, state, ts), latest row per step."""
    out = {}
    for r in sorted(rows, key=lambda r: r["ts"]):
        out[r["step"]] = r["state"]
    return out


def guard_skip_rows(persona: str, reason: str, run_id: str, catalogue: dict, ts=None) -> list:
    """Trusted SKIP results for a persona whose job refused to run as the wrong identity (written by the runner)."""
    rows = []
    for tid, meta in catalogue.items():
        personas = meta.get("personas") or list((meta.get("expected") or {}))
        if persona not in personas or meta.get("source") == "evidence":
            continue
        exp = (meta.get("expected") or {}).get(persona, "")
        rows.append({"run_id": run_id, "test_id": tid, "layer": int(meta.get("layer", 0)),
                     "title": meta.get("title", tid), "persona": persona, "status": "SKIP", "expected": str(exp),
                     "observed": redact(reason)[:2000], "evidence": json.dumps({"recorded_by": "runner (trusted)"}),
                     "doc_url": meta.get("doc", ""), "ts": ts or now()})
    return rows


def results_query(dashboard_json: dict) -> str:
    """The dashboard's own `results` dataset SQL (one run, MISSING / PENDING included) plus a stable order. Its
    parameters: mode (AUDIT | LAB), run (a run label) and run_id; see result_args."""
    ds = next(d for d in dashboard_json["datasets"] if d["name"] == "results")
    return "".join(ds["queryLines"]) + "\nORDER BY layer, test_id, persona"


def result_args(mode: str, run_id: str | None = None) -> dict:
    """The results dataset's parameters for one run: run_id, else the default run of `mode` (results_heading)."""
    return {"mode": mode, "run": "", "run_id": run_id or ""}


def _run_mode(r: dict) -> str:
    return "LAB" if str(r.get("mode") or "").upper() in ("LAB", "DEMO") else "AUDIT"


def _run_class(r: dict) -> int:
    """As the dashboard's DEFAULT_CLASS (scripts/gen_dashboard.py): 0 SUCCESS (no status: an older register's finished
    run), 1 finished with another status (FAILED), 2 unfinished."""
    st = r.get("status")
    finished = st is None or (r.get("finished_at") is not None and st != "RUNNING")
    return 2 if not finished else 0 if (st or "SUCCESS") == "SUCCESS" else 1


def _run_state(r: dict) -> str:
    """'is unfinished', 'FAILED: no results recorded' (its register counts say nothing was recorded), 'FAILED'."""
    if _run_class(r) == 2:
        return "is unfinished"
    counts = [r.get(f"n_{k}") for k in ("pass", "fail", "skip", "manual", "info")]
    empty = any(c is not None for c in counts) and not any(c for c in counts)
    return f"{r.get('status')}" + (": no results recorded" if empty else "")


def results_heading(register: list, mode: str, shown: str) -> str:
    """What `./lab results` without --run shows and why: the dashboard's default run of `mode` (the latest SUCCESS run,
    else the latest finished, else the latest), and the newest run of the mode it skipped, if any."""
    runs = sorted((r for r in register if _run_mode(r) == mode),
                  key=lambda r: (str(r.get("started_at") or ""), str(r.get("run_id"))), reverse=True)
    i = next((k for k, r in enumerate(runs) if r.get("run_id") == shown), None)
    if i is None:
        return f"{mode} run {shown}"
    cls = _run_class(runs[i])
    head = f"latest {('successful ', 'finished ', '')[cls]}{mode} run {shown}"
    notes = [[], [f"{runs[i].get('status')}; no successful {mode} run"], [f"unfinished; no finished {mode} run"]][cls]
    if i:                                          # newer runs of the mode were skipped: name the newest
        n = runs[0]
        more = f", and {i - 1} more newer run{'s' if i > 2 else ''}" if i > 1 else ""
        notes.append(f"the newer run {n['run_id']} {_run_state(n)}{more}; show it with ./lab results --run "
                     f"{n['run_id']}")
    return head + (f" ({'; '.join(notes)})" if notes else "")


def resolve_run(register: list, ref: str) -> str:
    """A run ID from --run: the whole run ID, or its tag as the dashboard shows it (the last characters, or the RUN
    label itself: '2026-12-17 08:36 Asia/Singapore · 7bf7ba'). Exactly one run must match."""
    ref = ref.strip().removesuffix(" (unfinished)").split("·")[-1].strip()
    ids = [str(r.get("run_id")) for r in register]
    hits = [x for x in ids if x == ref] or [x for x in ids if ref and x.endswith(ref)]
    if len(hits) != 1:
        raise Stop(f"--run {ref!r}: {'no run' if not hits else str(len(hits)) + ' runs'} in the run register match "
                   "(give the whole run ID)")
    return hits[0]


def display_zone(value) -> str | None:
    """The bundle variable display_timezone if usable: an IANA time zone ID ('Asia/Singapore') or UTC, else None (the
    runner then records UTC, which the dashboard shows). Only the dashboard's labels use it; stored times stay UTC."""
    v = str(value or "").strip()
    if v.upper() in ("UTC", "ETC/UTC"):
        return "UTC"
    if not re.fullmatch(r"[A-Za-z]+(?:/[A-Za-z0-9_+-]+)+", v):
        return None
    try:
        import zoneinfo
        zoneinfo.ZoneInfo(v)
    except Exception:  # noqa: BLE001 - unknown zone (or no zone database): not recorded
        return None
    return v


REGISTER_COUNTS = {"n_pass": "PASS", "n_fail": "FAIL", "n_skip": "SKIP", "n_manual": "MANUAL", "n_info": "INFO",
                   "n_pending": "PENDING", "n_missing": "MISSING"}


def register_counts(counts: dict) -> dict:
    """The register's count columns from {status: n} (summarize_results)."""
    return {col: int(counts.get(st, 0)) for col, st in REGISTER_COUNTS.items()}


def suite_mode_label(suite_modes: dict, run_id: str, default: str) -> str:
    """AUDIT | LAB of a suite, from the generation record (suites of earlier versions: the install's own mode)."""
    return (suite_modes or {}).get(run_id) or default


def summarize_results(rows: list) -> dict:
    """{'suite': id, 'mode': m, 'counts': {status: n}, 'missing': [...], 'pending': [...]} from result dicts."""
    counts, missing, pending = {}, [], []
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
        if r["status"] == "MISSING":
            missing.append(f"{r['test_id']}/{r['persona']}")
        elif r["status"] == "PENDING":
            pending.append(f"{r['test_id']}/{r['persona']}")
    suites = sorted({r.get("suite_run_id") for r in rows if r.get("suite_run_id")})
    return {"suite": suites[0] if len(suites) == 1 else (suites or None), "counts": dict(sorted(counts.items())),
            "missing": missing, "pending": pending,
            "mode": next((r.get("suite_mode") for r in rows if r.get("suite_mode")), None)}


def rows_csv(rows: list) -> str:
    """CSV text of rows (dicts): every column any row has, in order of first appearance, None as empty."""
    cols = list(dict.fromkeys(k for r in rows for k in r))
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(cols)
    for d in rows:
        wr.writerow(["" if d.get(c) is None else d.get(c) for c in cols])
    return buf.getvalue()


def export_rows(results: list, detail: list) -> list:
    """The rows of a CSV export: the results (row_kind 'result') and the inventory detail rows of the same runs
    (row_kind 'inventory_detail'), in one file."""
    return [{"row_kind": "result", **r} for r in results] + [{"row_kind": "inventory_detail", **d} for d in detail]


def schema_leftovers(inventory: dict) -> list:
    """['table x', 'function y', ...] from {kind: [names]}: anything still in a schema."""
    return [f"{kind} {n}" for kind, names in sorted(inventory.items()) for n in sorted(names)]


# --------------------------------------------------------------------------------------------
# Discovery, preflight table, resume, schedule (pure)
# --------------------------------------------------------------------------------------------
def _v(x):
    return getattr(x, "value", x)


def tracked_warehouse_choices(source_dir: str | None) -> list:
    """The warehouse choice files databricks.yml itself includes (the Git-folder workflow): [] | ['existing'] | ..."""
    import yaml
    if not source_dir:
        return []
    try:
        with open(os.path.join(source_dir, "databricks.yml")) as f:
            inc = (yaml.safe_load(f) or {}).get("include") or []
    except (OSError, ValueError, AttributeError):
        inc = []
    return [k for k, path in WAREHOUSE_CHOICES.items() if path in inc]


def warehouse_choice(source_dir: str | None) -> str | None:
    """'existing' | 'created' | 'both' | None: the SQL warehouse choice a bundle source makes (databricks.yml's include
    lines, plus the overlay ./lab install writes). Used before anything is deployed, to check choice B early, and to
    stop when the Git-folder choice and the installer's choice are both active."""
    import yaml
    if not source_dir:
        return None
    found = set(tracked_warehouse_choices(source_dir))
    tracked = len(found)
    try:
        with open(os.path.join(source_dir, OVERLAY_FILE)) as f:
            ov = yaml.safe_load(f) or {}
        ov_choice = "created" if ((ov.get("resources") or {}).get("sql_warehouses")) else "existing"
    except (OSError, ValueError, AttributeError):
        ov_choice = None
    if ov_choice and tracked:
        return "both"                               # databricks.yml chooses AND ./lab install's overlay chooses
    if ov_choice:
        found.add(ov_choice)
    return "both" if len(found) > 1 else (found.pop() if found else None)


OVERLAY_FILE = os.path.join(".databricks", "lab", "warehouse", "choice.yml")   # written by ./lab install
WORKFLOW_CONFLICT = (
    "databricks.yml includes a warehouse choice file (the Git-folder workflow) and ./lab install writes its own "
    f"choice ({OVERLAY_FILE}). Use one workflow: for ./lab install, comment out the `- warehouse/...` include line "
    f"in databricks.yml again; for the Git folder, delete {OVERLAY_FILE} (docs/workspace-setup.md, 'Shell or Git "
    "folder')")


def warehouse_kind(wh) -> str:
    """serverless | pro | classic, from a SQL warehouse's API object."""
    if getattr(wh, "enable_serverless_compute", False):
        return "serverless"
    return "pro" if str(_v(getattr(wh, "warehouse_type", "")) or "").upper() == "PRO" else "classic"


def lab_warehouse_name(prefix: str, target: str) -> str:
    """The name warehouse/lab_created.yml gives the lab's own warehouse (choice B)."""
    return f"{prefix_ok(prefix, 'prefix')}_genai_{target}_wh"


LAB_WAREHOUSE_TAG = "genai_governance_lab"         # custom tag of the lab's own warehouse: <prefix>_<target>


def lab_warehouse_check(w, admin: bool, me=None) -> str | None:
    """None if the caller can let the bundle create the lab's own serverless warehouse (choice B), else why not:
    creating a SQL warehouse needs workspace admin or the allow-cluster-create entitlement (directly or through a
    group), and serverless SQL must be enabled in the workspace."""
    why = []
    if not admin:
        ents = {str(_v(getattr(e, "value", e))) for e in (getattr(me, "entitlements", None) or [])}
        for g in (getattr(me, "groups", None) or []):
            if "allow-cluster-create" in ents:
                break
            try:
                ents |= {str(_v(getattr(e, "value", e))) for e in (w.groups.get(g.value).entitlements or [])}
            except Exception:  # noqa: BLE001 - an unreadable group grants nothing provable
                pass
        if "allow-cluster-create" not in ents:
            why.append("you may not create SQL warehouses (not a workspace admin, no allow-cluster-create "
                       "entitlement)")
    try:
        on = getattr(w.warehouses.get_workspace_warehouse_config(), "enable_serverless_compute", None)
    except Exception as e:  # noqa: BLE001
        on, err = None, first_line(e, 120)
    else:
        err = None
    if on is False:
        why.append("serverless SQL warehouses are not enabled in this workspace")
    elif on is None:
        why.append(f"serverless SQL availability can't be read ({err or 'no answer'})")
    return "; ".join(why) + ": choose an existing warehouse instead" if why else None


def warehouse_label(wh) -> str:
    """'name (serverless, Small, RUNNING)': how a warehouse is shown (install list, preflight). Never chooses one."""
    return (f"{getattr(wh, 'name', None) or '?'} ({warehouse_kind(wh)}, {getattr(wh, 'cluster_size', None) or '?'}, "
            f"{_v(getattr(wh, 'state', None)) or '?'})")


KA_NAME_RE = re.compile(r"^ka-[0-9a-f]{8}-endpoint$")     # Agent Bricks Knowledge Assistant endpoint names


def _tags(ep) -> dict:
    """Serving endpoints have `tags`, vector search endpoints `custom_tags`: {key: value} of either."""
    tags = list(getattr(ep, "tags", None) or []) + list(getattr(ep, "custom_tags", None) or [])
    return {getattr(t, "key", None): getattr(t, "value", None) for t in tags}


# Endpoints Agent Bricks creates and manages for a Knowledge Assistant or a multi-agent supervisor: never used.
MANAGED_ENDPOINT_RE = re.compile(r"^(ka|mas)-[0-9a-f]{8}-")


def pick_endpoints(target: str, vs_endpoints: list | None, serving: list | None) -> dict:
    """Optional endpoints: {'vs_endpoint' | 'agent_endpoint' | 'ka_endpoint': (name or '', reason)}. None for a list
    means it couldn't be read (-> SKIP with that reason).
    * vs_endpoint (lab: V-01, V-02): only an ONLINE vector search endpoint tagged lab_synthetic=true, because the lab
      creates its index there and adds CAN_USE for its groups (both recorded and removed by uninstall); an untagged
      or Agent Bricks-managed endpoint is never touched.
    * agent_endpoint (lab: S-01): only a READY serving endpoint tagged lab_synthetic=true, because the lab adds a
      CAN_QUERY entry on it; an untagged endpoint is never touched.
    * ka_endpoint (R-01, both targets): the first Knowledge Assistant endpoint; a read-only configuration check."""
    out = {}
    if target == "lab":
        if vs_endpoints is None:
            out["vs_endpoint"] = ("", "couldn't list vector search endpoints")
        else:
            online = sorted(str(e.name) for e in vs_endpoints
                            if "ONLINE" in str(_v(getattr(getattr(e, "endpoint_status", None), "state", "")) or "")
                            and _tags(e).get("lab_synthetic") == "true"
                            and not MANAGED_ENDPOINT_RE.match(str(e.name)))
            out["vs_endpoint"] = (online[0], "ONLINE vector search endpoint tagged lab_synthetic=true") if online else \
                ("", "no ONLINE vector search endpoint tagged lab_synthetic=true (tag one to include V-01, V-02; "
                     "Agent Bricks-managed endpoints are never used)")
        if serving is None:
            out["agent_endpoint"] = ("", "couldn't list serving endpoints")
        else:
            tagged = sorted(str(e.name) for e in serving if _tags(e).get("lab_synthetic") == "true"
                            and not KA_NAME_RE.fullmatch(str(e.name)) and not MANAGED_ENDPOINT_RE.match(str(e.name))
                            and str(_v(getattr(getattr(e, "state", None), "ready", "")) or "") == "READY")
            out["agent_endpoint"] = (tagged[0], "READY serving endpoint tagged lab_synthetic=true") if tagged else \
                ("", "no READY serving endpoint tagged lab_synthetic=true (tag a synthetic agent to include S-01)")
    if serving is None:
        out["ka_endpoint"] = ("", "couldn't list serving endpoints")
    else:
        ka = sorted(str(e.name) for e in serving if KA_NAME_RE.fullmatch(str(e.name)))
        out["ka_endpoint"] = (ka[0], "Knowledge Assistant endpoint (configuration read only)") if ka else \
            ("", "no Knowledge Assistant endpoint in this workspace")
    return out


ENDPOINT_TESTS = {"vs_endpoint": "V-01, V-02", "agent_endpoint": "S-01", "ka_endpoint": "R-01"}
ST_RUN = "will run"
ST_SKIP = "will SKIP"
ST_MANUAL = "manual step"
ST_STOP = "STOP"


def shown_digest(kind: str, rep: dict) -> dict:
    """Pure: the parts of a shown report that must still hold when the next cell acts on it. preflight: the
    deployment, every row's status and item (details such as a warehouse's RUNNING / STOPPED state may change), the
    inventory state and the checksum a re-seal would seal, the resume point. uninstall plan: the deployment
    generation, what it removes and the checksum it seals. evidence check: the suite, tables and personas."""
    if kind == "preflight":
        return {"root": rep.get("root"), "rows": [[r[0], r[1]] for r in rep.get("rows") or []],
                "inventory": rep.get("inventory"), "sha": rep.get("proposed_inventory_sha"),
                "resume": rep.get("resume"), "personas": rep.get("personas")}
    if kind == "uninstall plan":
        return {"generation": rep.get("generation"),
                "bundle_resources": [list(x) for x in rep.get("bundle_resources") or []],
                "sha": rep.get("proposed_inventory_sha")}
    return {k: rep.get(k) for k in ("suite", "sealed_table_ids", "personas", "root")}


def render_dicts(rows: list) -> str:
    """A table of dict rows (columns from the first row), every row and value in full."""
    cols = list(rows[0]) if rows else []
    cells = [[str(r.get(c) if r.get(c) is not None else "") for c in cols] for r in rows]
    width = [max([len(c)] + [len(x[i]) for x in cells]) for i, c in enumerate(cols)]
    line = lambda vals: "  ".join(v.ljust(width[i]) for i, v in enumerate(vals)).rstrip()  # noqa: E731
    return "\n".join([line(cols), line(["-" * n for n in width])] + [line(x) for x in cells])


def render_table(rows: list) -> str:
    """The preflight table: rows of (status, item, detail)."""
    w1 = max([len(r[0]) for r in rows] + [6])
    w2 = max([len(r[1]) for r in rows] + [4])
    lines = [f"{'status'.ljust(w1)}  {'item'.ljust(w2)}  detail", f"{'-' * w1}  {'-' * w2}  {'-' * 6}"]
    lines += [f"{a.ljust(w1)}  {b.ljust(w2)}  {c}" for a, b, c in rows]
    return "\n".join(lines)


def resume_decision(rows: list, plan: list, generation: str | None, keep=None) -> tuple:
    """(suite to resume or None, finished steps) from the step log of this deployment generation: the latest suite
    whose plan isn't finished is resumed; if the latest suite finished, a new suite starts. keep(run_id) -> bool: only
    suites of the requested run mode (an unfinished LAB run is never resumed by an AUDIT run, and vice versa)."""
    mine = [r for r in rows if generation and r.get("generation") == generation and r.get("run_id")
            and (keep is None or keep(r["run_id"]))]
    if not mine:
        return None, set()
    latest = max(mine, key=lambda r: str(r.get("ts") or ""))["run_id"]
    done = {s for s, st in latest_states([r for r in mine if r["run_id"] == latest]).items() if st == "SUCCESS"}
    if pending_steps(plan, done):
        return latest, done
    return None, set()


def finished_suite(rows: list, plan: list, generation: str | None, keep=None) -> str | None:
    """The latest suite of this generation in the step log whose every plan step succeeded (keep: as above)."""
    mine = [r for r in rows if generation and r.get("generation") == generation and r.get("run_id")
            and (keep is None or keep(r["run_id"]))]
    by_suite = {}
    for r in mine:
        by_suite.setdefault(r["run_id"], []).append(r)
    done = [(max(str(x.get("ts") or "") for x in rs), sid) for sid, rs in by_suite.items()
            if not pending_steps(plan, {s_ for s_, st in latest_states(rs).items() if st == "SUCCESS"})]
    return max(done)[1] if done else None


def evidence_at(finished: _dt.datetime, hours: int = EVIDENCE_DELAY_H) -> _dt.datetime:
    """When the one-off evidence run happens: `hours` after the suite finished, on a whole minute (UTC)."""
    t = finished.astimezone(_dt.timezone.utc) + _dt.timedelta(hours=hours, minutes=1)
    return t.replace(second=0, microsecond=0)


def evidence_cron(at: _dt.datetime) -> str:
    """Quartz cron that fires exactly once: second minute hour day month ? year."""
    return f"0 {at.minute} {at.hour} {at.day} {at.month} ? {at.year}"


def manual_index(text: str) -> list:
    """[(M-xx, control, who)] from the index table of docs/manual-steps.md."""
    out = []
    for line in (text or "").splitlines():
        m = re.match(r"^\| (M-\d\d) \| (.+?) \| (.+?) \|$", line.strip())
        if m:
            out.append(m.groups())
    return out


def manual_results(rows: list) -> list:
    """[(test/persona, instruction)] for the MANUAL results of a suite (never blocking, listed at the end)."""
    return [(f"{r['test_id']}/{r['persona']}", str(r.get("observed") or "")[:300]) for r in rows
            if r.get("status") == "MANUAL"]


def bundle_dashboard_check(rid: str, sealed: dict | None, root: str, live) -> str | None:
    """None if `live` may be trashed as this deployment's bundle dashboard: its ID is in the SEALED bundle inventory
    (the bundle state recorded it when the inventory was sealed) and it still lives inside the deployment folder.
    Anything else is a dashboard the bundle didn't provably deploy: never trashed."""
    if str(rid) not in {str(v) for v in ((sealed or {}).get("dashboards") or {}).values()}:
        return "its ID is not in the sealed bundle inventory"
    parent = ws_path(str(getattr(live, "parent_path", "") or "")).rstrip("/")
    root = ws_path(str(root or "")).rstrip("/")
    if not parent:
        return "its folder isn't readable, so it can't be matched to the deployment folder"
    if not root or not (parent == root or parent.startswith(root + "/")):
        return f"it is in {parent}, outside the deployment folder {root or '(unknown)'}"
    return None


def lab_warehouse_delete_check(rid: str, sealed: dict | None, prefix: str, target: str, live) -> str | None:
    """None if `live` may be deleted as the lab's own warehouse: its ID is the sealed inventory's lab_warehouse, and it
    still has the name and tag warehouse/lab_created.yml gives it. Anything else is never deleted."""
    if str(rid) != str(((sealed or {}).get("sql_warehouses") or {}).get("lab_warehouse") or ""):
        return "its ID is not the lab warehouse of the sealed bundle inventory"
    want = lab_warehouse_name(prefix, target)
    if getattr(live, "name", None) != want:
        return f"its name is {getattr(live, 'name', None)!r}, not {want!r}"
    tags = {str(getattr(t, "key", "")): str(getattr(t, "value", "")) for t in
            (getattr(getattr(live, "tags", None), "custom_tags", None) or [])}
    if tags.get(LAB_WAREHOUSE_TAG) != f"{prefix}_{target}":
        return f"it doesn't carry the tag {LAB_WAREHOUSE_TAG}={prefix}_{target}"
    return None


RUNNER_FILES = ("generation.json", "identity_store.json", "teardown_checkpoint.json")
BUNDLE_STATE_FILES = ("deployment.json", "metadata.json", "terraform.tfstate", "resources.json")
EXPECTED_DIRS = ("state", "files", "artifacts", "artifacts/.internal", "runner")   # created empty by bundle / runner
NOTEBOOK_EXTS = (".py", ".sql", ".scala", ".r", ".ipynb")


def deployed_objects(doc) -> dict:
    """{deployment-root-relative path: object type} of what the bundle recorded in state/deployment.json: every
    synced file (notebooks without their extension) and the bundle's own state files. {} if doc isn't a readable
    deployment record (then nothing the bundle synced can be proven)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("files"), list) or not doc.get("id"):
        return {}
    out = {f"state/{n}": "FILE" for n in BUNDLE_STATE_FILES}
    for f in doc["files"]:
        lp = str((f or {}).get("local_path") or "")
        parts = lp.split("/")
        if not lp or lp.startswith("/") or any(x in ("", ".", "..") for x in parts):
            continue                                       # never a path outside files/
        nb = (f or {}).get("is_notebook") is True
        if nb:
            stem, ext = posixpath.splitext(lp)
            lp = stem if ext.lower() in NOTEBOOK_EXTS else lp
        out[f"files/{lp}"] = "NOTEBOOK" if nb else "FILE"
    return out


def inventory_from(doc, resources: dict | None = None) -> dict | None:
    """The validated inventory of a bundle deployment: deployment ID, seq, {path: type} from the deployment record, the
    bundle state's dashboards and SQL warehouses ({kind: {resource key: ID}}, INVENTORY_KINDS; dashboards are deployed
    into resources/), the expected folders and a sha256 over all of it. None if doc isn't a readable deployment
    record."""
    objects = deployed_objects(doc)
    if not objects:
        return None
    dirs = set(EXPECTED_DIRS)
    for rel in list(objects) + [f"runner/{n}" for n in RUNNER_FILES]:
        parts = rel.split("/")[:-1]
        dirs.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    res = {kind: {str(k): str(v) for k, v in sorted(((resources or {}).get(kind) or {}).items()) if v}
           for kind in INVENTORY_KINDS}
    if res["dashboards"]:
        dirs.add("resources")                       # the bundle's resource_path: where it deploys its dashboards
    inv = {"deployment_id": str(doc.get("id")), "seq": doc.get("seq"), "objects": objects, "dirs": sorted(dirs),
           "kinds": list(INVENTORY_KINDS)}
    inv.update({kind: v for kind, v in res.items() if v})
    inv["sha256"] = inventory_sha(inv)
    return inv


def covered_kinds(inv: dict | None) -> tuple:
    """The resource kinds an inventory covers: every kind since this version; an inventory sealed by the previous
    version (no 'kinds' entry) covers only LEGACY_KINDS."""
    return tuple((inv or {}).get("kinds") or LEGACY_KINDS)


def project_inventory(inv: dict, kinds: tuple) -> dict:
    """inv restricted to `kinds`, in the previous version's format (no 'kinds' entry), with its checksum."""
    out = {k: inv[k] for k in ("deployment_id", "seq", "objects", "dirs")}
    out.update({k: inv[k] for k in kinds if inv.get(k)})
    out["sha256"] = inventory_sha(out)
    return out


class Unproven(Stop):
    """Ownership of something the runner would change can't be proven from its sealed records (sealed inventory,
    sealed IDs, creation receipts): nothing is changed. Never turned into a note."""


class ForeignJob(Unproven):
    """A job that is not provably the bound deployment's own (Runner.own_job): never swallowed into a note."""


def sealed_key(kind: str, rid, live: dict, sealed: dict | None) -> str:
    """Pure: the resource key under which `rid` is BOTH in the live bundle state (live: {key: ID} of that kind) and
    in the sealed inventory, which must cover the kind and verify against its checksum. Raw bundle state alone is
    never enough. Else Unproven."""
    rid = str(rid)
    if not sealed:
        raise Unproven(f"{kind} {rid}: no sealed bundle inventory for this deployment yet (run, or the uninstall plan, "
                       "seals it after you confirm): not changed")
    if inventory_sha(sealed) != sealed.get("sha256"):
        raise Unproven(f"{kind} {rid}: the sealed bundle inventory doesn't match its checksum: manual review")
    if kind not in covered_kinds(sealed):
        raise Unproven(f"{kind} {rid}: the sealed inventory was sealed by the previous version and doesn't cover "
                       f"{kind}: unproven, not changed (redeploy to upgrade: ./lab install <target>)")
    keys = [k for k, v in (live or {}).items() if str(v) == rid]
    if len(keys) != 1:
        raise Unproven(f"{kind} {rid}: not exactly once in the bundle state ({keys or 'absent'}): not changed")
    if str(((sealed.get(kind) or {}).get(keys[0])) or "") != rid:
        raise Unproven(f"{kind} {keys[0]} = {rid} in the bundle state is not in the sealed bundle inventory (it has "
                       f"{(sealed.get(kind) or {}).get(keys[0]) or 'nothing'} for {keys[0]}): not changed (manual review)")
    return keys[0]


def store_dropped_in_progress(cp: dict | None, full_schema: str, exists: dict) -> bool:
    """Pure: for an uninstall checkpoint written before the store drop was recorded in it (identity_store_dropped),
    True only if the sealed checkpoint proves THIS uninstall dropped the identity store: its runner_tables step (the
    only step that drops it) is the one in progress (every bundle resource before it destroyed, it not), the
    identities phase finished with the receipts copied into the checkpoint, and both store tables are verifiably
    absent. Anything else is not proof (the store guard stops)."""
    if not cp:
        return False
    ph = cp.get("phases") or {}
    done = set(ph.get("destroyed") or [])
    order = [f"{k}:{r}" for k, r in cp.get("bundle_resources") or []]
    key = f"runner_tables:{full_schema}"
    if key not in order or key in done:
        return False
    before = order[:order.index(key)]
    return (all(x in done for x in before) and ph.get("identities") in ("done", "pending_account_admin")
            and bool(cp.get("receipts")) and exists and not any(exists.values()))


def dep_mode_demo(cp: dict) -> bool:
    """The uninstall checkpoint's deployment is the lab target (it has the sandbox jobs and the model service)."""
    d = (cp or {}).get("deployment") or {}
    return "lab_setup" in (d.get("jobs") or {}) or bool(d.get("model_services"))


def epoch_ms(v) -> int | None:
    """Epoch milliseconds from an epoch-ms number or a zoned ISO 8601 / RFC 3339 timestamp; None if unreadable
    (malformed, out of range, no zone): never an exception."""
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)) or str(v).strip().isdigit():
            return int(v)
        m = re.fullmatch(r"(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", str(v).strip())
        if not m:
            return None                           # no zone (ambiguous) or not a timestamp
        zone = "+00:00" if m.group(3) == "Z" else m.group(3)
        d = _dt.datetime.fromisoformat(f"{m.group(1)}.{(m.group(2) or '0')[:6].ljust(6, '0')}{zone}")
        return int(d.timestamp() * 1000)
    except (ValueError, OverflowError, TypeError):
        return None


def uc_name(n) -> str:
    """A Unity Catalog name for comparison: backticks stripped, lower-case (UC names are case-insensitive)."""
    return str(n or "").replace("`", "").strip().lower()


def same_principal(a, b) -> bool:
    """Two principal names (user name, group, service principal application ID): equal ignoring case; empty never."""
    return bool(a) and bool(b) and str(a).strip().casefold() == str(b).strip().casefold()


# The platform creates a model service's inference table while it creates the service and stamps the service's
# create_time only when that finishes (seen live on ai-lab: the table 2.0 s earlier). The ownership proof accepts
# a table created at most this long before create_time; anything earlier is manual review.
INFERENCE_PROVISION_SKEW_MS = 60_000


def inference_ownership_decision(table: str, sealed_service: str, sealed_schema: str, deployer: str | None,
                                 service: dict | None, info, generation_start=None) -> tuple[str, str]:
    """Pure: ('drop', proof) if the model service's inference table provably belongs to the lab's service although no
    table ID was recorded (the platform creates it when Deploy creates the service, before the first run), else
    ('manual', why). service: the live model service (GET), info: the live Unity Catalog table info, both read right
    before the decision. ALL must hold: (a) the live service ID equals the sealed one; (b) the table is exactly the one
    the service's own inference-table configuration names; (c) it is in the sealed lab schema; (d) its owner is the
    deployer (who created the sealed generation record); (e) it was created no earlier than the service (its
    create_time, less INFERENCE_PROVISION_SKEW_MS: the platform creates the table while it creates the service and
    stamps create_time when that finishes, seen live 2 s later; only if the service has NO create_time, the generation
    start, strictly; present but unreadable: manual).
    Names compare per UC rules (no backticks, case-insensitive), owners case-insensitively. Anything missing or
    different: 'manual'; never an exception. The drop itself rechecks the table (inference_drop_recheck)."""
    svc = service or {}
    live_id = str(svc.get("full_name") or "") or str(svc.get("name") or "").removeprefix("model-services/")
    if not sealed_service or uc_name(live_id) != uc_name(sealed_service):
        return "manual", f"the live model service {live_id or '(no ID)'} is not the sealed {sealed_service}"
    conf = (svc.get("config") or {}).get("inference_table") or {}
    configured = str(conf.get("table") or "").removeprefix("tables/")
    if conf.get("is_deleted") or uc_name(configured) != uc_name(table):
        return "manual", f"the service's inference-table configuration names {configured or 'no table'}, not {table}"
    live_full = str(getattr(info, "full_name", None) or table)
    in_schema = ".".join(uc_name(getattr(info, k, None)) for k in ("catalog_name", "schema_name"))
    if uc_name(live_full) != uc_name(table) or not getattr(info, "table_id", None):
        return "manual", f"the live table is {live_full} (table ID {getattr(info, 'table_id', None)}), not {table}"
    if uc_name(table).rsplit(".", 1)[0] != uc_name(sealed_schema) or in_schema not in (".", uc_name(sealed_schema)):
        return "manual", f"{table} is not in the sealed lab schema {sealed_schema}"
    owner = getattr(info, "owner", None)
    if not same_principal(owner, deployer):
        return "manual", f"its owner {owner or '(unknown)'} is not the deployer {deployer or '(not recorded)'}"
    created = epoch_ms(getattr(info, "created_at", None))
    raw = svc.get("create_time")
    skew = 0
    if raw is None or raw == "":                  # missing only: the generation start instead (said in the proof)
        basis, since = "the generation start (the service exposes no create_time)", epoch_ms(generation_start)
    else:
        basis, since = "the model service's create_time", epoch_ms(raw)
        skew = INFERENCE_PROVISION_SKEW_MS        # the table is created during the service's creation, before it
        if since is not None:
            basis += f" less {skew // 1000} s (the table is created while the service is)"
    if created is None or since is None:
        return "manual", (f"creation time unreadable (table {getattr(info, 'created_at', None)}, {basis} "
                          f"{raw if raw not in (None, '') else generation_start})")
    if created < since - skew:
        return "manual", f"the table was created ({created}) before {basis} ({since - skew})"
    return "drop", (f"ownership: named by the sealed service {live_id}'s own inference-table configuration, in the "
                    f"sealed schema, owned by the deployer {deployer}, created no earlier than {basis}")


def inference_drop_recheck(table: str, sealed_schema: str, proof: dict, info) -> str | None:
    """Pure: None if the live table read right before the DROP is still the one the decision proved (same UC table ID
    and, when the decision recorded one, the same owner, still in the sealed lab schema), else why not."""
    want_id, want_owner = (proof or {}).get("table_id"), (proof or {}).get("owner")
    live_id, owner = getattr(info, "table_id", None), getattr(info, "owner", None)
    if not want_id or not live_id or str(live_id) != str(want_id):
        return f"table ID {live_id} right before the drop is not the decided {want_id} (replaced since)"
    if want_owner and not same_principal(owner, want_owner):
        return f"owner {owner or '(unknown)'} right before the drop is not the decided {want_owner}"
    full = uc_name(getattr(info, "full_name", None) or table)
    in_schema = ".".join(uc_name(getattr(info, k, None)) for k in ("catalog_name", "schema_name"))
    if full != uc_name(table) or full.rsplit(".", 1)[0] != uc_name(sealed_schema) or \
            in_schema not in (".", uc_name(sealed_schema)):
        return f"the live table {full} is no longer {table} in the sealed lab schema {sealed_schema}"
    return None


def without_unproven(resources: list, left: list, dep) -> list:
    """Pure: the uninstall's [(kind, ID)] without the resources a previous-version seal leaves unproven (`left`), and
    then without the deployment folder too: its bundle state is the record of what is left."""
    if not left:
        return list(resources)
    gone = {(k, str(v)) for k, _, v in left}
    keep = [(kind, rid) for kind, rid in resources if (RESOURCE_KIND.get(kind), str(rid)) not in gone]
    return [(kind, rid) for kind, rid in keep if kind != "bundle_folder"]


def is_legacy_seal(sealed: dict | None) -> bool:
    """A seal of the previous version: it exists but doesn't cover every resource kind."""
    return bool(sealed) and set(covered_kinds(sealed)) != set(INVENTORY_KINDS)


def upgrade_unproven(dep_state: dict, sealed: dict | None) -> list:
    """Pure: [(kind, key, ID)] of bundle-state resources in kinds a previous-version seal doesn't cover. They are never
    sealed by a confirmation, only by ./lab install's own verified deploy; until then uninstall leaves them."""
    if not is_legacy_seal(sealed):
        return []
    return [(k, key, str(v)) for k in INVENTORY_KINDS if k not in covered_kinds(sealed)
            for key, v in sorted((dep_state.get(k) or {}).items())]


def unsealed_entries(dep_state: dict, sealed: dict | None) -> list:
    """Pure: every bundle-state resource ({kind: {key: ID}}) the sealed inventory doesn't prove ([] = all proven)."""
    out = []
    for kind in INVENTORY_KINDS:
        for key, rid in sorted((dep_state.get(kind) or {}).items()):
            try:
                sealed_key(kind, rid, dep_state.get(kind), sealed)
            except Unproven as e:
                out.append(str(e))
    return out


def inventory_sha(inv: dict) -> str:
    """sha256 over the inventory; each INVENTORY_KINDS entry is covered whenever it is non-empty (an inventory without
    them keeps the checksum it was sealed with)."""
    body = {k: inv.get(k) for k in ("deployment_id", "seq", "objects", "dirs")}
    if inv.get("kinds"):                            # absent in an inventory sealed by the previous version
        body["kinds"] = inv["kinds"]
    body.update({k: inv[k] for k in INVENTORY_KINDS if inv.get(k)})
    return sha256(json.dumps(body, sort_keys=True, default=str))


def inventory_delta(sealed: dict | None, live: dict | None) -> list:
    """EVERY difference between two inventories, never truncated: [(change, path, sealed type, live type)] with change
    'added' | 'removed' | 'changed', sorted by path."""
    old = dict((sealed or {}).get("objects") or {})
    new = dict((live or {}).get("objects") or {})
    for kind in INVENTORY_KINDS:
        old.update({f"{kind}:{k}": f"{kind.upper()} {v}" for k, v in ((sealed or {}).get(kind) or {}).items()})
        new.update({f"{kind}:{k}": f"{kind.upper()} {v}" for k, v in ((live or {}).get(kind) or {}).items()})
    out = [("added", k, "", new[k]) for k in set(new) - set(old)]
    out += [("removed", k, old[k], "") for k in set(old) - set(new)]
    out += [("changed", k, old[k], new[k]) for k in set(old) & set(new) if old[k] != new[k]]
    return sorted(out, key=lambda x: (x[1], x[0]))


def delta_counts(delta: list) -> str:
    n = {c: sum(1 for x in delta if x[0] == c) for c in ("added", "removed", "changed")}
    return f"{n['added']} added, {n['removed']} removed, {n['changed']} changed (every entry listed below)"


def inventory_change(sealed: dict | None, live: dict | None) -> tuple:
    """Compare the sealed inventory with the live deployment record.
    -> ('ok' | 'seq_only' | 'unsealed' | 'missing' | 'redeploy' | 'tampered', detail)
    seq_only  deployed again with identical content (same ID, objects and folders; only seq moved): re-sealed
              without asking. redeploy: the ID or seq moved and the content changed: re-sealed only by an authorized
              install or a run confirmed for exactly that inventory. tampered: same ID and seq but other content (an
              unexplained change: fail closed)."""
    if sealed and inventory_sha(sealed) != sealed.get("sha256"):
        return "tampered", "the sealed inventory doesn't match its own checksum"
    if live is None:
        return ("missing", "the bundle's deployment record (state/deployment.json) is missing or unreadable")
    if not sealed:
        return "unsealed", f"no inventory sealed yet ({len(live['objects'])} recorded objects)"
    if covered_kinds(sealed) != covered_kinds(live):
        # sealed by the previous version (dashboards and warehouses only): compare what it covers; the jobs, schemas
        # and model services still need a seal, confirmed like a first seal (partial_seal)
        st, detail = inventory_change(sealed, project_inventory(live, covered_kinds(sealed)))
        if st in ("ok", "seq_only"):
            missing = [k for k in covered_kinds(live) if k not in covered_kinds(sealed)]
            return "partial_seal", (f"sealed by the previous version without {', '.join(missing)}: those are "
                                    "unproven until ./lab install redeploys (never sealed by a confirmation)")
        return st, detail
    if live["sha256"] == sealed["sha256"]:
        return "ok", f"matches the sealed inventory ({len(sealed['objects'])} objects)"
    same_content = live["objects"] == sealed["objects"] and live["dirs"] == sealed["dirs"] and \
        all((live.get(k) or {}) == (sealed.get(k) or {}) for k in INVENTORY_KINDS)
    if same_content and live["deployment_id"] == sealed["deployment_id"]:
        return "seq_only", f"deployed again with identical content (seq {sealed.get('seq')} -> {live.get('seq')})"
    delta = delta_counts(inventory_delta(sealed, live))
    if (live["deployment_id"], live.get("seq")) == (sealed["deployment_id"], sealed.get("seq")):
        return "tampered", f"same deployment ID and seq as the sealed inventory, but other content: {delta}"
    return "redeploy", (f"deployed again (ID {sealed['deployment_id']} seq {sealed.get('seq')} -> "
                        f"{live['deployment_id']} seq {live.get('seq')}): {delta}")


NOTEBOOK_HEADERS = ("# Databricks notebook source", "-- Databricks notebook source", "// Databricks notebook source")


def workspace_kind(w, source_dir: str, rel: str) -> str | None:
    """'NOTEBOOK' | 'FILE' for an object of a bundle source inside the workspace (a Git folder), from the Workspace
    API's object type, None if there is none. Through the /Workspace FUSE view a Git folder lists a notebook without
    its extension, and reading it fails (Errno 95, seen live), so the file-based check can't classify it. A synced
    .lvdash.json is listed as a DASHBOARD there; the bundle records it as a file."""
    path = ws_path(posixpath.join(source_dir.rstrip("/"), rel))
    try:
        t = str(_v(getattr(w.workspace.get_status(path), "object_type", "")) or "")
    except Exception:  # noqa: BLE001 - not found or unreadable: no counterpart (fail closed)
        return None
    if t == "NOTEBOOK":
        return "NOTEBOOK"
    if t == "FILE" or (t == "DASHBOARD" and rel.endswith(".lvdash.json")):
        return "FILE"
    return None


def source_kind(source_dir: str, rel: str) -> str | None:
    """'NOTEBOOK' | 'FILE' for a file of the bundle source (the checkout or Git folder the runner runs from), None if
    there is none. A notebook is an .ipynb, or a source file whose first line is a Databricks notebook header."""
    p = os.path.join(source_dir, *rel.split("/"))
    if not os.path.isfile(p):
        return None
    if rel.lower().endswith(".ipynb"):
        return "NOTEBOOK"
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            first = f.readline().strip()
    except OSError:
        return None
    return "NOTEBOOK" if first in NOTEBOOK_HEADERS else "FILE"


def in_databricks() -> bool:
    """True inside Databricks compute (a notebook or job), where /Workspace/... and /Users/... are workspace paths."""
    return bool(os.environ.get("DATABRICKS_RUNTIME_VERSION"))


def source_reader(source_dir: str | None, workspace_reader):
    """workspace_reader for a bundle source in the workspace, None (the file system) for a local checkout.
    A /Workspace/ path is a workspace path (a Git folder); a /Users/ path only inside Databricks, since on macOS
    it is a local home folder. Any other path is a local checkout when it has databricks.yml; otherwise the
    file-system check reports the source unavailable."""
    if not source_dir:
        return None
    if source_dir.startswith("/Workspace/") or (source_dir.startswith("/Users/") and in_databricks()
                                                 and not os.path.isfile(os.path.join(source_dir, "databricks.yml"))):
        return workspace_reader
    return None


def source_mismatches(objects: dict, source_dir: str | None, kind_of=None, resources: dict | None = None) -> list:
    """Every synced entry (files/...) of an inventory without a counterpart in the bundle source: same relative path,
    same notebook / file type. A notebook is synced without its extension, so its source is <path>.<ext> (or <path>
    itself where the Workspace shows notebooks without one). The bundle's own state files have no source. Every
    dashboard and SQL warehouse of the bundle state ({kind: {key: ID}}) must be one the lab's bundle source declares
    (BUNDLE_DECLARED, its declaring file present)."""
    kind_of = kind_of or (lambda rel: source_kind(source_dir, rel))
    if not source_dir or kind_of("databricks.yml") != "FILE":
        return [f"the bundle source isn't available here ({source_dir}): no entry can be checked"]
    bad = []
    for kind in INVENTORY_KINDS:
        for key, rid in sorted(((resources or {}).get(kind) or {}).items()):
            decl = BUNDLE_DECLARED[kind].get(key)
            if not decl or kind_of(decl) != "FILE":
                bad.append(f"{kind} {key} ({rid}): not one the lab's bundle source declares")
    for rel, t in sorted(objects.items()):
        if not rel.startswith("files/"):
            continue
        lp = rel[len("files/"):]
        if t == "NOTEBOOK":
            ok = any(kind_of(lp + ext) == "NOTEBOOK" for ext in NOTEBOOK_EXTS) or \
                kind_of(lp) == "NOTEBOOK"
        else:
            ok = kind_of(lp) == "FILE"
        if not ok:
            have = kind_of(lp) or next((kind_of(lp + e) for e in NOTEBOOK_EXTS
                                                        if kind_of(lp + e)), None)
            bad.append(f"{rel} ({t}): " + (f"the source has it as a {have}" if have else "not in the bundle source"))
    return bad


def deployed_by_this_install(before: dict | None, after: dict | None) -> str | None:
    """None if `after` (read right after a deploy) can only be the record that deploy wrote, else why not."""
    if after is None:
        return "no bundle deployment record after the deploy"
    if before is not None:
        if after["deployment_id"] != before["deployment_id"]:
            return (f"the deployment ID changed across the deploy ({before['deployment_id']} -> "
                    f"{after['deployment_id']})")
        if not isinstance(after.get("seq"), int) or not isinstance(before.get("seq"), int) or \
                after["seq"] <= before["seq"]:
            return f"the deployment record's seq didn't advance with this deploy ({before.get('seq')} -> {after.get('seq')})"
    return None


def delete_order(item: tuple) -> tuple:
    """Files first; the bundle's state files after them (deployment.json last of those); the runner's own records
    after that (generation.json last); then folders deepest first, the root last."""
    path, otype = item
    if otype == "DIRECTORY":
        return (9, -path.count("/"), path)
    base = posixpath.basename(path)
    if "/state/" in path:
        return (5 if base == "deployment.json" else 4, 0, path)
    if "/runner/" in path:
        return (7 if base == "generation.json" else 6, 0, path)
    return (1, 0, path)


def folder_decisions(objs: list, root: str, recorded: dict, dashboards: dict, dirs=None) -> tuple:
    """Decide every object in a deployment folder BEFORE anything is deleted. Location is never ownership: an object
    is deleted only if a record names it.
    objs        [(workspace path, object type, resource_id)] of everything under root, recursively
    recorded    {root-relative path: object type} the bundle recorded for this deployment (deployed_objects)
    dashboards  {dashboard ID: root-relative path or None} the bundle state or the runner recorded
    The runner's own record files (runner/<RUNNER_FILES>) are recorded by name. A folder is deleted only if its path
    is expected (EXPECTED_DIRS, or a parent of a recorded path) and, as everything else must be proven too, it is
    empty by then. -> (delete [(path, type)]: files first, then folders deepest first, the root last;
                       manual [why]: anything else; with any manual item the caller deletes nothing)"""
    root = ws_path(root).rstrip("/")
    owned = dict(recorded)
    owned.update({f"runner/{n}": "FILE" for n in RUNNER_FILES})
    want_dirs = set(EXPECTED_DIRS) if dirs is None else set(dirs)
    if dirs is None and dashboards:
        want_dirs.add("resources")                  # where the bundle deploys its dashboards
    for rel in list(owned) + [r for r in dashboards.values() if r]:
        parts = rel.split("/")[:-1]
        if dirs is None or rel.startswith("runner/"):
            want_dirs.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    files, dirs_, manual = [], [], []
    for path, otype, rid in objs:
        path = ws_path(str(path)).rstrip("/")
        otype = str(otype or "")
        if not path.startswith(root + "/"):
            manual.append(f"{path}: outside the deployment folder")
            continue
        rel = path[len(root) + 1:]
        if otype == "DIRECTORY":
            if rel in want_dirs:
                dirs_.append(path)
            else:
                manual.append(f"{path} (folder): not on the lab's expected paths")
        elif otype == "DASHBOARD" and rel.endswith(".lvdash.json") and owned.get(rel) == "FILE":
            # a synced .lvdash.json file: the Workspace presents it as a dashboard object (seen live); the sealed
            # inventory names exactly this path as a file the bundle deployed
            files.append((path, otype))
        elif otype == "DASHBOARD":
            rid = str(rid or "")
            if rid in dashboards and dashboards[rid] in (None, rel):
                files.append((path, otype))
            else:
                manual.append(f"{path} (dashboard {rid or '?'}): not a dashboard the lab recorded")
        elif owned.get(rel) == otype:
            files.append((path, otype))
        else:
            manual.append(f"{path} ({otype or 'unknown type'}): not recorded as deployed by the lab"
                          + (f" (recorded as {owned[rel]})" if rel in owned else ""))
    out = sorted(files, key=delete_order) + sorted(((d, "DIRECTORY") for d in set(dirs_)), key=delete_order)
    return out + [(root, "DIRECTORY")], manual


def dashboard_title(prefix: str, target: str) -> str:
    """The display name resources/results.dashboard.yml gives the bundle's results dashboard."""
    return f"GenAI governance lab – results ({prefix}, {target})"


# --------------------------------------------------------------------------------------------
# SQL backends: Spark in a notebook, the Statement Execution API on a SQL warehouse from the shell. Both run one
# statement with named parameters (:name) and return rows as dicts.
# --------------------------------------------------------------------------------------------
class SparkSql:
    def __init__(self, spark):
        self.spark = spark

    def run(self, statement: str, args: dict | None = None, catalog: str | None = None,
            schema: str | None = None) -> list:
        if catalog:
            self.spark.sql(f"USE CATALOG {q(catalog)}")
        if schema:
            self.spark.sql(f"USE SCHEMA {q(schema)}")
        df = self.spark.sql(statement, args=args) if args else self.spark.sql(statement)
        return [r.asDict() for r in df.collect()]

    def exists(self, full: str) -> bool:
        return self.spark.catalog.tableExists(full)


class SqlError(Exception):
    """A failed statement. error_code is the warehouse's structured code (e.g. TABLE_OR_VIEW_NOT_FOUND)."""

    def __init__(self, error_code: str, message: str):
        super().__init__(f"[{error_code}] {message}")
        self.error_code = error_code


def sql_param(name_: str, value) -> dict:
    """Statement Execution parameter for one Python value (typed, so INT and TIMESTAMP columns accept it)."""
    if value is None:
        return {"name": name_, "value": None, "type": "STRING"}
    if isinstance(value, bool):
        return {"name": name_, "value": "true" if value else "false", "type": "BOOLEAN"}
    if isinstance(value, int):
        return {"name": name_, "value": str(value), "type": "INT"}
    if isinstance(value, _dt.datetime):
        return {"name": name_, "value": value.isoformat(), "type": "TIMESTAMP"}
    return {"name": name_, "value": str(value), "type": "STRING"}


_INT_TYPES = {"INT", "LONG", "SHORT", "BYTE", "BIGINT", "SMALLINT", "TINYINT", "INTEGER"}


def sql_rows(columns: list, data: list) -> list:
    """Rows of a JSON_ARRAY result (every value a string) as dicts, integers and booleans converted."""
    out = []
    for row in data or []:
        d = {}
        for c, v in zip(columns, row):
            t = str(c.get("type_name") or "").upper()
            if v is not None and t in _INT_TYPES:
                v = int(v)
            elif v is not None and t == "BOOLEAN":
                v = str(v).lower() == "true"
            d[c["name"]] = v
        out.append(d)
    return out


class WarehouseSql:
    """The shell path's SQL: one statement at a time on the lab's serverless SQL warehouse, results inline."""

    def __init__(self, w, warehouse_id, sleep=time.sleep, timeout_s: int = 900):
        self.w, self._wh, self.sleep, self.timeout_s = w, warehouse_id, sleep, timeout_s

    def warehouse(self) -> str:
        return self._wh() if callable(self._wh) else self._wh

    def run(self, statement: str, args: dict | None = None, catalog: str | None = None,
            schema: str | None = None) -> list:
        body = {"statement": statement, "warehouse_id": self.warehouse(), "wait_timeout": "30s",
                "on_wait_timeout": "CONTINUE", "disposition": "INLINE", "format": "JSON_ARRAY"}
        if catalog:
            body["catalog"] = catalog
        if schema:
            body["schema"] = schema
        if args:
            body["parameters"] = [sql_param(k, v) for k, v in args.items()]
        r = self.w.api_client.do("POST", "/api/2.0/sql/statements", body=body) or {}
        deadline = time.time() + self.timeout_s
        while (r.get("status") or {}).get("state") in ("PENDING", "RUNNING"):
            if time.time() > deadline:
                self.w.api_client.do("POST", f"/api/2.0/sql/statements/{r['statement_id']}/cancel")
                raise SqlError("TIMEOUT", f"statement didn't finish in {self.timeout_s} s")
            self.sleep(2)
            r = self.w.api_client.do("GET", f"/api/2.0/sql/statements/{r['statement_id']}") or {}
        st = r.get("status") or {}
        if st.get("state") != "SUCCEEDED":
            err = st.get("error") or {}
            raise SqlError(str(err.get("error_code") or st.get("state") or "FAILED"),
                           str(err.get("message") or "statement failed")[:2000])
        cols = ((r.get("manifest") or {}).get("schema") or {}).get("columns") or []
        res = r.get("result") or {}
        data = list(res.get("data_array") or [])
        while res.get("next_chunk_internal_link"):
            res = self.w.api_client.do("GET", res["next_chunk_internal_link"]) or {}
            data += res.get("data_array") or []
        return sql_rows(cols, data)

    def exists(self, full: str) -> bool:
        try:
            self.w.tables.get(full)
            return True
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return False
            raise


# --------------------------------------------------------------------------------------------
# Table adapter: the runner's ONLY SQL surface for its own tables (faked in tests)
# --------------------------------------------------------------------------------------------
_PROP_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")


class Tables:
    def __init__(self, sql):
        self.sql = sql if hasattr(sql, "run") else SparkSql(sql)

    @staticmethod
    def _q(full: str) -> str:
        parts = full.split(".")
        if len(parts) != 3:
            raise ValueError(f"not a three-part table name: {full!r}")
        return ".".join(q(p) for p in parts)

    def exists(self, full: str) -> bool:
        self._q(full)
        return self.sql.exists(full)

    def create(self, full: str, columns: str, comment: str, props: dict):
        """CREATE TABLE without IF NOT EXISTS: fails if the table already exists."""
        for k, v in props.items():
            if not (_PROP_RE.fullmatch(k) and _PROP_RE.fullmatch(v)):
                raise ValueError(f"invalid table property {k!r}")
        if not re.fullmatch(r"[A-Za-z0-9 ,:._()-]{1,300}", comment):
            raise ValueError("invalid comment")
        tp = ", ".join(f"'{k}' = '{v}'" for k, v in props.items())
        self.sql.run(f"CREATE TABLE {self._q(full)} ({columns}) COMMENT '{comment}' TBLPROPERTIES ({tp})")

    def props(self, full: str) -> dict:
        return {r["key"]: r["value"] for r in self.sql.run(f"SHOW TBLPROPERTIES {self._q(full)}")}

    def rows(self, full: str, where: dict | None = None) -> list:
        where = where or {}
        cond = " AND ".join(f"{q(k)} = :w_{k}" for k in where) or "TRUE"
        return self.sql.run(f"SELECT * FROM {self._q(full)} WHERE {cond}",
                            args={f"w_{k}": v for k, v in where.items()})

    def insert(self, full: str, row: dict):
        cols = list(row)
        self.sql.run(f"INSERT INTO {self._q(full)} ({', '.join(q(c) for c in cols)}) VALUES "
                     f"({', '.join(':v_' + c for c in cols)})", args={f"v_{c}": row[c] for c in cols})

    def insert_many(self, full: str, columns: str, rows: list):
        """Insert rows in one statement: one JSON parameter, parsed by from_json (typed by `columns`)."""
        if not rows:
            return
        cols = [c.strip().split(" ", 1) for c in columns.split(",")]
        for c, t in cols:
            q(c)
            if not re.fullmatch(r"[A-Z]+", t.strip()):
                raise ValueError(f"invalid column type {t!r}")
        struct = ", ".join(f"{c}: {'STRING' if t.strip() == 'TIMESTAMP' else t.strip()}" for c, t in cols)
        select = ", ".join(f"to_timestamp({q(c)}) AS {q(c)}" if t.strip() == "TIMESTAMP" else q(c) for c, t in cols)
        payload = json.dumps([{c: (r.get(c).isoformat() if hasattr(r.get(c), "isoformat") else r.get(c))
                               for c, _ in cols} for r in rows], default=str)
        self.sql.run(f"INSERT INTO {self._q(full)} ({', '.join(q(c) for c, _ in cols)}) SELECT {select} FROM "
                     f"(SELECT inline(from_json(:rows, 'ARRAY<STRUCT<{struct}>>')))", args={"rows": payload})

    def update(self, full: str, where: dict, values: dict):
        sets = ", ".join(f"{q(k)} = :s_{k}" for k in values)
        cond = " AND ".join(f"{q(k)} = :w_{k}" for k in where)
        self.sql.run(f"UPDATE {self._q(full)} SET {sets} WHERE {cond}",
                     args={**{f"s_{k}": v for k, v in values.items()}, **{f"w_{k}": v for k, v in where.items()}})

    def columns(self, full: str) -> dict:
        """{column: type} of a table (DESCRIBE; the partition / detail sections excluded)."""
        out = {}
        for r in self.sql.run(f"DESCRIBE TABLE {self._q(full)}"):
            c = str(r.get("col_name") or "")
            if not c or c.startswith("#"):
                break
            out[c] = str(r.get("data_type") or "").lower()
        return out

    def add_columns(self, full: str, columns: str):
        self.sql.run(f"ALTER TABLE {self._q(full)} ADD COLUMNS ({columns})")

    def drop(self, full: str):
        self.sql.run(f"DROP TABLE {self._q(full)}")


RECEIPT_COLS = ("kind STRING, role STRING, display_name STRING, scim_id STRING, application_id STRING, "
                "binding STRING, generation STRING, proof STRING, state STRING, note STRING, updated_at STRING")
BINDING_COLS = ("kind STRING, role STRING, display_name STRING, scim_id STRING, application_id STRING, "
                "origin STRING, binding STRING, generation STRING, note STRING, updated_at STRING")
STEPS_COLS = ("run_id STRING, step STRING, job_key STRING, job_run_id STRING, state STRING, detail STRING, ts STRING, "
              "generation STRING")


# --------------------------------------------------------------------------------------------
# Identity store: runner-created, protected, receipts apart from bindings
# --------------------------------------------------------------------------------------------
class IdentityStore:
    """Receipts (what this runner created, with proof; never overwritten, only their state changes) and bindings
    (which identities the personas use now). Both tables must have been created by this runner: a creation record
    in the deployment folder holds their UC table IDs and a store ID that is also a table property."""

    def __init__(self, r: "Runner", dep: Deployment, binding: str, generation: str | None):
        self.r, self.dep, self.binding, self.generation = r, dep, binding, generation
        self.cfg = r.cfg
        self.record_path = f"{dep.root}/{RUNNER_DIR}/identity_store.json"
        self.full = {k: f"{self.cfg.full_schema}.{t}" for k, t in (("receipts", RECEIPTS_T), ("bindings", BINDINGS_T))}
        self.record = None

    # -- creation proof --------------------------------------------------------------------------
    def _load_record(self):
        try:
            text = self.r.read_text(self.record_path)
        except FileNotFoundError:
            return None
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return None
            raise Stop(f"identity store record {self.record_path} not readable: {first_line(e, 150)}")
        rec = unseal(text, f"identity store record {self.record_path}")
        if rec.get("binding") != self.binding:
            raise Stop(f"identity store record {self.record_path} is bound to another deployment/account/workspace: "
                       "not used")
        if not self.generation or rec.get("generation") != self.generation:
            raise Stop(f"identity store record {self.record_path} belongs to deployment generation "
                       f"{rec.get('generation') or '(none)'}, the live deployment is {self.generation or '(none)'}: "
                       "state can't be proven, not used")
        return rec

    def open(self, create: bool, verify_protection: bool = True) -> bool:
        """True if the store is usable (verified). create=True creates it when neither record nor tables exist.
        verify_protection=False (uninstall only) opens a store that others can write, marked untrusted: its receipts
        are then never used to delete anything."""
        rec = self._load_record()
        exists = {k: self.r.tables.exists(f) for k, f in self.full.items()}
        if rec is None:
            if any(exists.values()):
                raise Stop("identity tables " + ", ".join(f for k, f in self.full.items() if exists[k]) +
                           " exist but this runner has no creation record for them: not trusted. Inspect and drop "
                           "them by hand (or use another schema).")
            if not create:
                return False
            if not self.generation:
                raise Stop("no deployment generation: the identity store can't be created")
            store_id = uuid.uuid4().hex
            props = {STORE_PROP: store_id, BINDING_PROP: sha256(self.binding)[:32]}
            for k, cols in (("receipts", RECEIPT_COLS), ("bindings", BINDING_COLS)):
                props_k = {**props, KIND_PROP: k}
                self.r.tables.create(self.full[k], cols, "GenAI governance lab: runner identity store. Owner only",
                                     props_k)
            ids = {k: self.r.table_id(f) for k, f in self.full.items()}
            self.record = {"binding": self.binding, "generation": self.generation, "store_id": store_id, "tables": ids,
                           "created_by": self.r.me.user_name, "created_at": str(now())}
            self.r.write_text(self.record_path, seal(self.record))
            self.r.log(f"identity store created: {', '.join(self.full.values())} (record {self.record_path})")
        else:
            missing = [f for k, f in self.full.items() if not exists[k]]
            if missing:
                raise Stop(f"identity store tables missing ({missing}) although the record {self.record_path} exists: "
                           "state can't be proven; restore them or resolve by hand")
            for k, f in self.full.items():
                if self.r.table_id(f) != rec["tables"].get(k):
                    raise Stop(f"{f} is not the table this runner created (table ID differs from the record)")
                p = self.r.tables.props(f)
                if p.get(STORE_PROP) != rec["store_id"] or p.get(BINDING_PROP) != sha256(self.binding)[:32]:
                    raise Stop(f"{f} doesn't carry this runner's store marker: not trusted")
            self.record = rec
        self.untrusted = False
        if verify_protection:
            self.check_protected()
        else:
            try:
                self.check_protected()
            except Unprotected:
                self.untrusted = True
        return True

    def check_protected(self):
        """Fail closed if anyone but the caller can write the store (effective privileges, including inherited)."""
        me = self.r.me.user_name
        problems = []
        for f in self.full.values():
            try:
                eff = self.r.api("GET", f"{UC}/effective-permissions/table/{f}")
            except Exception as e:  # noqa: BLE001
                raise Stop(f"can't read the effective permissions of {f} ({first_line(e, 120)}): protection unproven")
            problems += [f"{f}: {x}" for x in unexpected_writers(eff, self.r.trusted_writers())]
            refused = self.r.owner_refusal()
            if refused and f"catalog owner: {refused}" not in problems:
                problems.append(f"catalog owner: {refused}")
            owner = self.r.table_owner(f)
            if owner != me:
                problems.append(f"{f}: owned by {owner}, not {me}")
        if problems:
            raise Unprotected("identity store is writable by others; not trusted:\n  " + "\n  ".join(problems))

    # -- records ---------------------------------------------------------------------------------
    def _same_generation(self, rows: list, what: str) -> list:
        other = sorted({str(r.get("generation") or "(none)") for r in rows if r.get("generation") != self.generation})
        if other:
            raise Stop(f"{what} hold records of another deployment generation ({', '.join(other)}; live "
                       f"{self.generation}): state can't be proven, not used")
        return rows

    def receipts(self) -> list:
        return self._same_generation(self.r.tables.rows(self.full["receipts"], {"binding": self.binding}),
                                     self.full["receipts"])

    def bindings(self) -> list:
        return self._same_generation(self.r.tables.rows(self.full["bindings"], {"binding": self.binding}),
                                     self.full["bindings"])

    def require_verified(self, what: str):
        """Every write to the store needs a store open() verified (or created) in this run: its creation record and
        table IDs / markers. Else Unproven, nothing written."""
        if not self.record:
            raise Unproven(f"identity store {', '.join(self.full.values())}: not verified by this run; {what} refused")

    def add_receipt(self, kind, role, display_name, scim_id, application_id, proof):
        """A new receipt. Receipts are never replaced: a second receipt for the same kind/role/ID is refused."""
        self.require_verified("receipt")
        if any(r["kind"] == kind and r["role"] == role and r["scim_id"] == str(scim_id) for r in self.receipts()):
            raise Stop(f"a receipt for {kind} {role} {scim_id} already exists: not overwritten")
        self.r.tables.insert(self.full["receipts"], {
            "kind": kind, "role": role, "display_name": display_name, "scim_id": str(scim_id or ""),
            "application_id": application_id or "", "binding": self.binding, "generation": self.generation,
            "proof": json.dumps(proof, default=str), "state": "active", "note": "", "updated_at": str(now())})

    def set_receipt_state(self, rec: dict, state: str, note: str):
        self.require_verified("receipt state")
        self.r.tables.update(self.full["receipts"], {"kind": rec["kind"], "role": rec["role"],
                                                     "scim_id": rec["scim_id"], "binding": self.binding},
                             {"state": state, "note": note[:500], "updated_at": str(now())})

    def set_binding(self, kind, role, display_name, scim_id, application_id, origin, note=""):
        """Bindings are replaceable (switching to the manual fallback); receipts are not touched."""
        self.require_verified("binding")
        where = {"kind": kind, "role": role, "binding": self.binding}
        row = {"generation": self.generation, "display_name": display_name, "scim_id": str(scim_id or ""), "application_id": application_id or "",
               "origin": origin, "note": note, "updated_at": str(now())}
        if self.r.tables.rows(self.full["bindings"], where):
            self.r.tables.update(self.full["bindings"], where, row)
        else:
            self.r.tables.insert(self.full["bindings"], {**where, **row})

    def drop(self):
        """Drop both tables (only after every receipt is resolved), verified as this runner's tables first."""
        self.require_verified("drop")
        for k, f in self.full.items():
            if not self.r.tables.exists(f):
                continue
            if (self.r.table_id(f) != self.record["tables"].get(k)
                                or self.r.tables.props(f).get(STORE_PROP) != self.record["store_id"]):
                raise Stop(f"{f} is not this runner's table: not dropped")
            self.r.tables.drop(f)


# --------------------------------------------------------------------------------------------
# The runner (talks to Databricks)
# --------------------------------------------------------------------------------------------
class Runner:
    """spark: a Spark session (notebook) or None (shell: SQL goes to the warehouse through the Statement Execution
    API). confirm: callable(text) -> bool (shell prompt); None = the `confirm` setting (notebook widget)."""

    def __init__(self, w, spark=None, cfg: Config = None, log=print, display=None, read_text=None, write_text=None,
                 sleep=time.sleep, tables=None, list_dir=None, sql=None, confirm=None, docs_dir=None,
                 bound_root=None, started_from="shell", account=None):
        self.w, self.spark, self.cfg, self.log = w, spark, cfg, log
        # shell only (./lab run --account-profile): an AccountClient of an account admin's own login, used for the
        # read-only account inventory (GET requests only); None: the account items are recorded as not_collected
        self.account = account
        self.started_from = started_from   # shell | git_folder: recorded in the run register
        self._bound_root = bound_root      # None: this user's default bundle root for the target (bundle_root)
        self.display = display or self._print_rows
        # Synchronous Workspace API, not the /Workspace FUSE mount: FUSE writes are flushed asynchronously, so a
        # checkpoint written just before its folder is deleted can be lost or recreate the folder (seen live).
        self.read_text = read_text or self._ws_read
        self.write_text = write_text or self._ws_write
        self.list_dir = list_dir or self._ws_list
        self.sleep = sleep
        self.sql = sql or (SparkSql(spark) if spark is not None else WarehouseSql(w, self.warehouse, sleep=sleep))
        self.tables = tables or Tables(self.sql)
        self.confirm = confirm
        self.source_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
        self.docs_dir = docs_dir or os.path.join(self.source_dir, "docs")
        self.host = w.config.host.rstrip("/")
        self._me = None
        self._dep = None
        self._ws = None
        self._wh = None
        self._resumed = False                            # teardown resumed from a home-folder checkpoint
        self._endpoints = None
        self._gen = {}                                   # deployment root -> generation ID (verified)
        self._shown = {}                                 # token -> (kind, digest) of reports this runner showed
        self._td_sealed = None                           # uninstall: the checkpoint's copy of the sealed inventory
        self._proven_ids = {}                            # (kind, SCIM ID) -> why this run may modify that identity
        self._steps_ok = False                           # the step log's runner marker was verified this run
        self.names = lab_names(cfg.resource_prefix)
        self.T = f"{q(cfg.catalog)}.{q(cfg.schema)}"

    # ---- basics ------------------------------------------------------------------------------
    def _ws_read(self, path: str) -> str:
        from databricks.sdk.service.workspace import ExportFormat
        with self.w.workspace.download(ws_path(path), format=ExportFormat.AUTO) as f:
            return f.read().decode("utf-8")

    def _ws_write(self, path: str, text: str):
        from databricks.sdk.service.workspace import ImportFormat
        self.require_record_path(path)
        p = ws_path(path)
        self.w.workspace.mkdirs(posixpath.dirname(p))
        self.w.workspace.upload(p, io.BytesIO(text.encode("utf-8")), format=ImportFormat.AUTO, overwrite=True)

    def require_record_path(self, path: str):
        """The runner writes workspace files only where its own records live: <bound root>/runner/ (generation,
        identity store record, checkpoint) and the export folder in the caller's home folder."""
        p = ws_path(path)
        ok = [ws_path(self.bound_root()).rstrip("/") + f"/{RUNNER_DIR}/", ws_path(self.home_export_dir()).rstrip("/") + "/"]
        if not any(p.startswith(x) and ".." not in p.split("/") for x in ok):
            raise Unproven(f"refusing to write {path}: not one of the runner's record locations ({', '.join(ok)})")

    def _ws_list(self, path: str) -> list:
        """File paths (with the /Workspace prefix) directly in a workspace folder; [] if the folder doesn't exist."""
        try:
            return [_fuse(o.path) for o in self.w.workspace.list(ws_path(path)) if o.path]
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return []
            raise Stop(f"can't list {path}: {first_line(e, 150)}")

    def _read_optional(self, path: str, what: str) -> str | None:
        """File text, or None only if it provably doesn't exist (FileNotFoundError / structured not-found)."""
        try:
            return self.read_text(path)
        except FileNotFoundError:
            return None
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return None
            raise Stop(f"{what} {path} not readable ({first_line(e, 150)}): state can't be proven")

    def api(self, method, path, query=None, body=None):
        return self.w.api_client.do(method, path, query=query, body=body)

    @property
    def me(self):
        if self._me is None:
            self._me = self.w.current_user.me()
        return self._me

    def workspace_id(self) -> str:
        if self._ws is None:
            self._ws = str(self.w.get_workspace_id())
        return self._ws

    def table_id(self, full: str) -> str:
        return str(self.w.tables.get(full).table_id)

    def table_owner(self, full: str) -> str:
        return str(self.w.tables.get(full).owner)

    def is_admin(self) -> bool:
        return any(getattr(g, "display", None) == "admins" for g in (self.me.groups or []))

    def require_admin(self):
        if not self.is_admin():
            raise Stop(f"{self.me.user_name} is not a workspace admin (not in the 'admins' group). Every identity and "
                       "run_as step needs it: ask a workspace admin to run the lab, or to add you (checklist item 4).")

    def bound_root(self) -> str:
        """The one deployment root every action of this runner is bound to: given (the notebook's detected root, the
        root ./lab install recorded) or this user's default bundle root for the target (databricks.yml sets no
        root_path)."""
        if not self._bound_root:
            self._bound_root = bundle_root(self.me.user_name, self.cfg.target)
        return self._bound_root

    def deployment(self) -> Deployment:
        if self._dep is None:
            self._dep = find_deployment(self.w, self.cfg, self.read_text, self.bound_root())
        if not same_root(self._dep.root, self.bound_root()):    # every time, also for a cached / resumed one
            raise Stop(f"the deployment at {self._dep.root} is not the one this run is bound to "
                       f"({self.bound_root()}): nothing is used or removed there (manual review)")
        check_target(self.cfg, self._dep)          # every time, also for a cached deployment
        return self._dep

    # ---- the only way to touch a job --------------------------------------------------------------
    # ---- ownership proofs: every change goes through one of these (test_nb_every_change_is_guarded) ---------------
    def bound_dep(self) -> Deployment:
        """The bound deployment: a teardown resumed from a checkpoint (no longer discoverable) uses the checkpoint's
        deployment, which _teardown_context bound to this root; otherwise deployment() (also bound)."""
        dep = self._dep if (self._resumed and self._dep is not None) else self.deployment()
        if not same_root(dep.root, self.bound_root()):
            raise Unproven(f"deployment {dep.root} is not {self.bound_root()}: nothing is changed there")
        return dep

    def sealed_inventory(self, dep: Deployment | None = None) -> dict | None:
        """The SEALED bundle inventory proofs are checked against: during an uninstall the copy its checkpoint took
        from the sealed generation record when it started (the record may be gone on resume), else the sealed
        generation record of the bound deployment."""
        if self._td_sealed is not None:
            return self._td_sealed
        return (self.generation_record(dep or self.bound_dep()) or {}).get("bundle_inventory")

    def sealed_chat_service(self, dep: Deployment) -> str:
        """The lab_setup job parameter sealed_chat_service: the model_services.lab_chat ID of the bound deployment's
        sealed bundle inventory, only when the bundle state names the same ID under lab_chat (sealed_key); else ''
        (setup then grants and rate-limits nothing on the service: manual review)."""
        rid = (getattr(dep, "model_services", None) or {}).get("lab_chat")
        try:
            return str(rid) if rid and self.require_sealed("model_services", rid) == "lab_chat" else ""
        except Unproven as e:
            self.log(f"NOTE: {e}")
            return ""

    def require_sealed(self, kind: str, rid, cp: dict | None = None) -> str:
        """The resource key of `rid`: it must be in the bound deployment's bundle state AND the sealed inventory under
        the same key (sealed_key). Raw bundle state alone never suffices. cp: an uninstall checkpoint, whose copy of
        the sealed inventory (taken when the uninstall started) is then the proof. Else Unproven."""
        dep = self.bound_dep()
        sealed = ((cp or {}).get("folder_inventory") or (cp or {}).get("bundle_inventory")) or self.sealed_inventory(dep)
        return sealed_key(kind, rid, getattr(dep, kind, None) or {}, sealed)

    def require_all_sealed(self, dep: Deployment, covered_only: bool = False):
        """Every resource the bundle state lists is proven by the sealed inventory, before an action changes anything:
        a tampered or stale state entry stops the whole action (nothing changed), never only that one resource.
        covered_only (uninstall under a previous-version seal): only the kinds that seal covers; the others are
        upgrade_unproven and left for manual review, never changed."""
        sealed = self.sealed_inventory(dep)
        kinds = covered_kinds(sealed) if covered_only and is_legacy_seal(sealed) else INVENTORY_KINDS
        bad = unsealed_entries({k: getattr(dep, k, None) or {} for k in kinds}, sealed)
        if bad:
            raise Unproven("the bundle state doesn't match the sealed bundle inventory; nothing was changed (manual "
                           "review):\n  " + "\n  ".join(bad))

    def prove_identity(self, kind: str, scim_id: str, why: str):
        """Record that THIS runner proved the identity (created it with a receipt, or decided to reuse it from its
        receipt / lab marker / the verified manual fallback) before anything modifies it (require_identity)."""
        self._proven_ids[(kind, str(scim_id))] = why

    def require_identity(self, kind: str, scim_id: str) -> str:
        why = self._proven_ids.get((kind, str(scim_id)))
        if not why:
            raise Unproven(f"{kind} {scim_id} was not proven to be the lab's by this run (receipt, marker or the "
                           "verified manual fallback): not changed")
        return why

    def own_job(self, job_id, missing_ok: bool = False, sealed: bool = True):
        """The job `job_id`, proven to be this bound deployment's own: its ID is in the bound deployment's bundle
        state and (sealed=True, for any change) in the SEALED inventory under the same key, AND it is
        bundle-deployed from exactly the bound root (job_root). Else ForeignJob, before anything is changed.
        sealed=False only for read-only checks (preflight, the root check before the first seal).
        missing_ok: None for a structured not-found."""
        dep = self.bound_dep()
        jid = str(job_id)
        if jid not in {str(v) for v in (dep.jobs or {}).values()}:
            raise ForeignJob(f"refusing to touch job {jid}: it isn't in the bundle state of {dep.root} (manual review)")
        if sealed:
            try:
                sealed_key("jobs", jid, dep.jobs, self.sealed_inventory(dep))
            except Unproven as e:
                raise ForeignJob(f"refusing to change, run or delete job {jid}: {e}") from None
        try:
            job = self.w.jobs.get(int(jid))
        except Exception as e:  # noqa: BLE001
            if missing_ok and is_not_found(e):
                return None
            raise Stop(f"couldn't read job {jid}: {first_line(e, 150)}")
        jr = job_root(job)
        if not (same_root(jr, self.bound_root()) and same_root(jr, dep.root)):
            raise ForeignJob(f"refusing to change, run or delete job {jid}: it belongs to deployment root "
                       f"{jr or '(not a bundle job)'}, not {self.bound_root()} (manual review)")
        return job

    def job_write(self, op: str, job_id, **kw):
        """Every job update / run / delete goes through here (test_nb_every_job_write_goes_through_own_job): the
        root proof (own_job) immediately before the call."""
        if op not in JOB_WRITES:
            raise ValueError(op)
        self.own_job(job_id)
        return getattr(self.w.jobs, op)(job_id=int(job_id), **kw)

    def require_own_jobs(self, dep: Deployment, missing_ok: bool = False, sealed: bool = True):
        """Every job of the deployment passes own_job, before an action changes anything."""
        for k, jid in sorted((dep.jobs or {}).items()):
            self.own_job(jid, missing_ok=missing_ok, sealed=sealed)

    def account_id(self) -> str:
        """The account ID (lab target: identities are account identities): the setting, else the CLI profile's."""
        v = self.cfg.account_id or str(getattr(self.w.config, "account_id", "") or "").strip()
        if v and not _ACCOUNT_RE.fullmatch(v):
            raise Stop(f"account_id {v!r} is not a lowercase UUID")
        return v

    def binding(self, dep: Deployment | None = None) -> str:
        d = dep or self.deployment()
        return make_binding(self.account_id(), self.workspace_id(), d.target, d.root, self.cfg, d.mode)

    def warehouse(self) -> str:
        """The SQL warehouse of this deployment: the bundle variable warehouse_id it was deployed with (the deployed
        lab_audit job's parameter). Never picked here: unset, invalid, not the one this install chose, or not
        accessible -> Stop. A teardown resumed from a checkpoint of an earlier version (no recorded warehouse) uses
        the warehouse ./lab install saved."""
        if self._wh is None:
            dep = self.deployment()
            wid = str(dep.warehouse_id or "").strip() or (self.cfg.warehouse_id if self._resumed else "")
            if not wid:
                raise Stop("the deployment has no SQL warehouse (the bundle variable warehouse_id is empty). Shell: "
                           f"./lab install {self.cfg.target} and pick one. Git folder: set warehouse_id in "
                           "databricks.yml, then Deploy again")
            try:
                name(wid, "warehouse_id")
            except ValueError as e:
                raise Stop(f"the deployment's warehouse_id {wid!r} is invalid ({e}): deploy again with a valid one")
            if self.cfg.warehouse_id and self.cfg.warehouse_id != wid:
                raise Stop(f"this install chose warehouse {self.cfg.warehouse_id}, but the deployment uses {wid}: "
                           f"./lab install {self.cfg.target} again to change it")
            try:
                wh = self.w.warehouses.get(wid)
            except Exception as e:  # noqa: BLE001
                raise Stop(f"the deployment's warehouse {wid} is not accessible to you ({first_line(e, 150)}): pick "
                           "a warehouse you can use and deploy again")
            own = wid in {str(v) for v in (dep.sql_warehouses or {}).values()}
            self._wh = (wid, warehouse_label(wh) + (", the lab's own warehouse (created by the bundle)" if own else
                                                     ", an existing warehouse"))
        return self._wh[0]

    def endpoints(self) -> dict:
        """Discovered optional endpoints {key: (name, reason)} (see pick_endpoints)."""
        if self._endpoints is None:
            vs = sv = None
            if self.cfg.run_suite == "demo":
                try:
                    vs = list(self.w.vector_search_endpoints.list_endpoints())
                except Exception:  # noqa: BLE001 - reported as a SKIP reason
                    vs = None
            try:
                sv = list(self.w.serving_endpoints.list())
            except Exception:  # noqa: BLE001
                sv = None
            self._endpoints = pick_endpoints("lab" if self.cfg.run_suite == "demo" else "audit", vs, sv)
        return self._endpoints

    def _print_rows(self, rows: list):
        if rows and "test_id" not in rows[0]:              # any other table: every row and column, untruncated
            self.log(render_dicts(rows))
            return
        cols = ("test_id", "persona", "status", "observed")
        for r in rows:
            self.log("  " + "  ".join(str(r.get(c) or "")[:110 if c == "observed" else 22].ljust(
                {"test_id": 6, "persona": 10, "status": 7}.get(c, 0)) for c in cols))

    # ---- deployment generation -----------------------------------------------------------------
    def generation_path(self, dep: Deployment) -> str:
        return f"{dep.root}/{RUNNER_DIR}/{GEN_FILE}"

    def generation(self, dep: Deployment, create: bool = False) -> str | None:
        """This deployment's generation ID (verified against the live deployment), or None if it has none yet and
        create is False. The record lives in the deployment folder, so a redeploy after teardown starts a new one."""
        if dep.root in self._gen:
            return self._gen[dep.root]
        p = self.generation_path(dep)
        key = deployment_key(self.workspace_id(), dep.target, dep.root, self.cfg)
        text = self._read_optional(p, "generation record")
        if text is not None:
            rec = unseal(text, f"generation record {p}")
            if rec.get("deployment_key") != key:
                raise Stop(f"generation record {p} is bound to another deployment: not used")
            if rec.get("audit_job") != dep.jobs.get("lab_audit"):
                raise Stop(f"generation record {p} was written for audit job {rec.get('audit_job')}, but this "
                           f"deployment's audit job is {dep.jobs.get('lab_audit')}: state can't be proven. Inspect the "
                           "deployment folder; remove the record only if nothing of the old deployment is left.")
            if not GEN_RE.fullmatch(str(rec.get("generation") or "")):
                raise Stop(f"generation record {p} holds no valid generation ID: not used")
            self._gen[dep.root] = rec["generation"]
            return rec["generation"]
        if not create:
            return None
        gen = new_generation_id()
        # Nothing is sealed here: the first seal is bound to the inventory a confirmed preflight / uninstall plan
        # showed, or to what ./lab install itself just deployed (reseal_inventory).
        self.write_text(p, seal({"generation": gen, "deployment_key": key, "audit_job": dep.jobs.get("lab_audit"),
                                 "bundle_inventory": None, "inventory_history": [],
                                 "created_by": self.me.user_name, "created_at": str(now()), "actions": []}))
        back = self._read_optional(p, "generation record")
        if back is None or unseal(back, f"generation record {p}").get("generation") != gen:
            raise Stop(f"generation record {p} didn't read back as written: not used")
        self.log(f"deployment generation {gen} recorded ({p})")
        self._gen[dep.root] = gen
        return gen

    def generation_record(self, dep: Deployment) -> dict | None:
        """The sealed generation record (None only if it provably doesn't exist)."""
        p = self.generation_path(dep)
        text = self._read_optional(p, "generation record")
        return None if text is None else unseal(text, f"generation record {p}")

    def update_generation(self, dep: Deployment, change) -> dict:
        """Apply change(record) to the sealed generation record, write it, and verify it reads back as written."""
        gen = self.generation(dep, create=True)
        p = self.generation_path(dep)
        rec = self.generation_record(dep)
        if rec is None or rec.get("generation") != gen:
            raise Stop(f"generation record {p} changed while in use: not trusted")
        change(rec)
        self.write_text(p, seal(rec))
        back = self.generation_record(dep)
        if back != rec:
            raise Stop(f"generation record {p} didn't read back as written: not used")
        return rec

    def mark_generation(self, dep: Deployment, action: str, detail: str = "") -> str:
        """Record in the generation record that `action` (personas / run) started for this generation, BEFORE it changes
        anything: teardown uses this as evidence of what ran."""
        rec = self.update_generation(dep, lambda r: r.setdefault("actions", []).append(
            {"action": action, "detail": detail, "by": self.me.user_name, "at": str(now())}))
        return rec["generation"]

    # ---- protected results tables: generation-bound creation and identity proof --------------
    def audit_result_table_id(self, full: str) -> str | None:
        """Return the live Unity Catalog ID, or None only on a structured not-found."""
        try:
            tid = self.w.tables.get(full).table_id
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return None
            raise Stop(f"couldn't read the Unity Catalog table ID ({first_line(e, 150)}): state can't be proven")
        if not tid:
            raise Stop("Unity Catalog returned no table ID: state can't be proven")
        return str(tid)

    def inference_table_full(self) -> str:
        """The lab model service's inference table: <catalog>.<lab schema>.<prefix>_chat_payload (the table name prefix
        resources/lab/lab_chat.model_service.yml gives it)."""
        return f"{self.cfg.full_schema}.{name(self.names['chat_inference_prefix'])}_payload"

    def record_inference_absence(self, dep: Deployment):
        """Before the first request can reach the model service in this generation: record once whether its inference
        table was absent (structured not-found). Like the results tables: only a table that was absent before and
        whose ID was recorded when it first appeared is ever dropped."""
        rec = self.generation_record(dep) or {}
        if rec.get("inference_table"):
            return
        full = self.inference_table_full()
        absent = self.audit_result_table_id(full) is None
        self.update_generation(dep, lambda r: r.__setitem__("inference_table", {
            "table": full, "absent_before": absent, "table_id": None, "checked_at": str(now())}))
        if not absent:
            self.log(f"NOTE: {full} existed before this generation's first run: uninstall won't drop it")

    def seal_inference_table(self, dep: Deployment):
        """The first time the runner sees the inference table (after each step, at the end of run, after evidence,
        at the start of uninstall: the platform writes it asynchronously, often after the last step), record its UC
        table ID once in the sealed generation record. Only for a table recorded absent before the first request;
        never overwritten."""
        rec = (self.generation_record(dep) or {}).get("inference_table") or {}
        if not rec.get("absent_before") or rec.get("table_id") or rec.get("table") != self.inference_table_full():
            return
        tid = self.audit_result_table_id(rec["table"])
        if tid:
            self.update_generation(dep, lambda r: r["inference_table"].update(
                {"table_id": tid, "recorded_at": str(now())}))
            self.log(f"inference table {rec['table']} appeared: its table ID is recorded (uninstall drops exactly it)")

    def record_results_absence(self, dep: Deployment):
        """Before the first results writer in this generation: for each table it can create, record whether it was
        absent (structured not-found). Entries are written once and never changed afterwards."""
        todo = {}
        rec = self.generation_record(dep) or {}
        known = rec.get("results_tables") or {}
        for t in AUDIT_RESULT_TABLES:
            if t not in known:
                full = f"{self.cfg.full_schema}.{t}"
                try:
                    absent = self.audit_result_table_id(full) is None
                except Stop as e:
                    raise Stop(f"{full}: {e}") from e
                todo[t] = {"absent_before": absent, "table_id": None, "checked_at": str(now())}
        if todo:
            self.update_generation(dep, lambda r: r.setdefault("results_tables", {}).update(todo))
            pre = [t for t, v in todo.items() if not v["absent_before"]]
            if pre:
                self.log(f"NOTE: {', '.join(pre)} existed before this generation's first run: teardown won't drop them")

    def check_results_ids(self, dep: Deployment):
        """Refuse to start a run unless every recorded protected-table ID still matches the live table."""
        proofs = (self.generation_record(dep) or {}).get("results_tables") or {}
        drift = []
        for t in AUDIT_RESULT_TABLES:
            recorded = (proofs.get(t) or {}).get("table_id")
            if not recorded:
                continue
            full = f"{self.cfg.full_schema}.{t}"
            try:
                live = self.audit_result_table_id(full)
            except Stop as e:
                drift.append(f"{full}: {e}")
                continue
            if live is None:
                drift.append(f"{full}: recorded table ID {recorded}, but the table is gone")
            elif live != str(recorded):
                drift.append(f"{full}: live table ID {live} differs from the recorded {recorded}")
        if drift:
            raise Stop("couldn't verify protected results tables against this generation's record; "
                       "nothing was run or written: " + "; ".join(drift)
                       + ". Inspect the tables and run uninstall-plan to check what needs manual review.")

    def sealed_results_ids(self, dep: Deployment, proofs: dict | None = None) -> str:
        """Compact job parameter sourced only from the verified, sealed generation record."""
        if proofs is None:
            proofs = (self.generation_record(dep) or {}).get("results_tables") or {}
        ids = {t: str(proofs[t]["table_id"]) for t in AUDIT_RESULT_TABLES
               if (proofs.get(t) or {}).get("table_id")}
        return json.dumps(ids, sort_keys=True, separators=(",", ":"))

    def require_sealed_results_ids(self, dep: Deployment) -> str:
        """All downstream protected-table writers require a complete current-generation ID set."""
        encoded = self.sealed_results_ids(dep)
        ids = json.loads(encoded)
        missing = [t for t in AUDIT_RESULT_TABLES if t not in ids]
        if missing:
            raise Stop("protected results tables have no sealed ID for this generation "
                       f"({', '.join(missing)}): write blocked")
        return encoded

    def create_and_seal_results_tables(self, dep: Deployment, retry: bool = False) -> str:
        """Plain-create each absent protected table and seal its live ID before any result row can be written."""
        rec = self.generation_record(dep) or {}
        proofs = rec.get("results_tables") or {}
        recorded = [t for t in AUDIT_RESULT_TABLES if (proofs.get(t) or {}).get("table_id")]
        later = [t for t in LATER_RESULT_TABLES if not (proofs.get(t) or {}).get("table_id")]
        if recorded and later and all(t in recorded for t in AUDIT_RESULT_TABLES if t not in LATER_RESULT_TABLES):
            # a generation sealed before these tables existed: create and seal exactly them (same absence proof)
            self._create_and_seal(dep, later, proofs)
            recorded = [t for t in AUDIT_RESULT_TABLES if
                        ((self.generation_record(dep) or {}).get("results_tables") or {}).get(t, {}).get("table_id")]
        if recorded:
            # A partial set can only be a retry after interrupted creation. Never recreate or infer the missing IDs.
            sealed = self.require_sealed_results_ids(dep)
            self.check_results_ids(dep)
            return sealed
        if retry:
            return self.require_sealed_results_ids(dep)
        incomplete = [t for t in AUDIT_RESULT_TABLES if t not in proofs]
        preexisting = [t for t in AUDIT_RESULT_TABLES if not (proofs.get(t) or {}).get("absent_before")]
        if incomplete or preexisting:
            detail = incomplete or preexisting
            raise Stop("protected results tables lack create-once absence proof "
                       f"({', '.join(detail)}): review manually; nothing was written")
        self._create_and_seal(dep, list(AUDIT_RESULT_TABLES), proofs)
        sealed = self.require_sealed_results_ids(dep)
        self.check_results_ids(dep)
        return sealed

    def _create_and_seal(self, dep: Deployment, tables: list, proofs: dict):
        """Plain-create each table of `tables` (each recorded absent before this generation's first writer) and seal
        its live ID in the generation record."""
        bad = [t for t in tables if not (proofs.get(t) or {}).get("absent_before")]
        if bad:
            raise Stop("protected results tables lack create-once absence proof "
                       f"({', '.join(bad)}): review manually; nothing was written")
        created = {}
        for table in tables:
            full = f"{self.cfg.full_schema}.{table}"
            try:
                self.tables.create(full, AUDIT_RESULT_COLUMNS[table],
                                   f"GenAI governance lab protected results: {table}",
                                   {KIND_PROP: "protected_results"})
            except Exception as e:  # noqa: BLE001 - resolve an exists race from live UC state, never error text
                try:
                    live = self.audit_result_table_id(full)
                except Stop as verify_error:
                    raise Stop(f"{full}: create failed and state couldn't be verified ({verify_error}); "
                               "review manually; nothing was written") from e
                if live is not None:
                    raise Stop(f"{full}: table appeared after the absence check; review manually; "
                               "nothing was written") from e
                raise Stop(f"{full}: CREATE TABLE failed ({first_line(e, 150)}); nothing was written") from e
            live = self.audit_result_table_id(full)
            if live is None:
                raise Stop(f"{full}: table wasn't visible after CREATE TABLE; ID not sealed; nothing was written")
            created[table] = live

        def seal_created(r):
            for table, table_id in created.items():
                proof = (r.get("results_tables") or {}).get(table) or {}
                if not proof.get("absent_before") or proof.get("table_id") not in (None, table_id):
                    raise Stop(f"{table}: results table creation proof changed while in use: not sealed")
                proof.update({"table_id": table_id, "recorded_at": str(now())})

        self.update_generation(dep, seal_created)

    def guarded_results_insert(self, dep: Deployment, full: str, row: dict):
        """Insert into a protected results table only after its just-in-time UC identity check."""
        table = full.rsplit(".", 1)[-1]
        if table not in AUDIT_RESULT_TABLES:
            raise Stop(f"{full} isn't a protected results table: write blocked")
        ids = json.loads(self.sealed_results_ids(dep))
        if table not in ids:
            raise Stop(f"{full} has no sealed table ID for this generation: write blocked")
        try:
            verify_sealed_table_id(full, ids, self.w)
        except RuntimeError as e:
            raise Stop(str(e)) from e
        self.tables.insert(full, row)

    def guarded_results_update(self, dep: Deployment, full: str, where: dict, values: dict):
        """Update rows of a protected results table (the run register) only after the same just-in-time UC identity
        check as guarded_results_insert."""
        table = full.rsplit(".", 1)[-1]
        if table not in AUDIT_RESULT_TABLES:
            raise Stop(f"{full} isn't a protected results table: write blocked")
        ids = json.loads(self.sealed_results_ids(dep))
        if table not in ids:
            raise Stop(f"{full} has no sealed table ID for this generation: write blocked")
        try:
            verify_sealed_table_id(full, ids, self.w)
        except RuntimeError as e:
            raise Stop(str(e)) from e
        self.tables.update(full, where, values)

    def audit_results_decisions(self, proofs: dict) -> list:
        """[(table, action, why)] for the audit results tables: action 'drop' (live UC ID equals the recorded one),
        'gone' (structured not-found), or 'manual' (no or incomplete proof, pre-existing, or replaced)."""
        out = []
        for t in AUDIT_RESULT_TABLES:
            full = f"{self.cfg.full_schema}.{t}"
            proof = proofs.get(t)
            action, why = sealed_table_drop_decision(full, (proof or {}).get("table_id"), self.w)
            if action == "gone":
                out.append((full, action, why))
                continue
            if not proof:
                out.append((full, "manual", "no creation record for this generation"))
            elif not proof.get("absent_before"):
                out.append((full, "manual", "it existed before this generation's first run"))
            elif not proof.get("table_id"):
                out.append((full, "manual", "its table ID was never recorded after creation"))
            else:
                out.append((full, action, why))
        return out

    def teardown_audit_results(self, cp: dict) -> list:
        """Drop the proven audit results tables (no IF EXISTS, no CASCADE), verify each is gone. If any table lacks exact
        proof, nothing is dropped and the manual-review items are returned; the caller stops."""
        decisions = self.audit_results_decisions(cp.get("results_tables") or {})
        manual = [f"{full}: {why}" for full, act, why in decisions if act == "manual"]
        if manual:
            return manual                     # decided first: nothing is dropped unless every table is proven
        dropped = cp.setdefault("audit_results_dropped", [])
        for full, act, why in decisions:
            if act != "drop":
                continue
            self.tables.drop(full)
            self._gone(lambda f=full: self.w.tables.get(f), f"table {full}")
            dropped.append(full)
            self.log(f"dropped (verified): {full} ({why})")
        return []

    def store(self, dep: Deployment | None = None, create_generation: bool = False) -> IdentityStore:
        d = dep or self.deployment()
        return IdentityStore(self, d, self.binding(d), self.generation(d, create=create_generation))

    # ---- account / workspace SCIM --------------------------------------------------------------
    def account_lookup(self, kind: str, display_name: str) -> list:
        """Account identities named exactly display_name. Filter by displayName only (never externalId), then compare
        in code; the proxy's filter is not trusted to be exact."""
        r = self.api("GET", f"{ACCOUNT_SCIM}/{kind}", query={"filter": f'displayName eq "{display_name}"'}) or {}
        return [x for x in (r.get("Resources") or []) if x.get("displayName") == display_name]

    def account_get(self, kind: str, scim_id: str):
        """dict; None only after a STRUCTURED not-found; {'error': ...} for anything else (never treated as gone)."""
        if not re.fullmatch(r"[0-9]{1,20}", str(scim_id or "")):
            return {"error": f"invalid recorded id {scim_id!r}"}
        try:
            return self.api("GET", f"{ACCOUNT_SCIM}/{kind}/{scim_id}")
        except Exception as e:  # noqa: BLE001
            return None if is_not_found(e) else {"error": first_line(e, 160)}

    # ---- preflight ---------------------------------------------------------------------------
    def preflight(self, echo: bool = True) -> dict:
        """The table of what `run` would do. Reads only; never raises for a finding (STOP rows block `run`).
        echo=False: one summary line instead of the table (run's re-check of a preflight shown earlier)."""
        cfg, rows = self.cfg, []

        def add(status, item, detail):
            rows.append((status, item, str(detail)))
        rep = {"target": cfg.target, "run_mode": cfg.run_label}
        lab_run = cfg.run_suite == "demo"          # LAB: personas, sandbox, every test; AUDIT: read-only checks only
        add(ST_RUN, "run mode", f"{cfg.run_label}: " + ("personas, sandbox and every test" if lab_run else
                                                         "the read-only workspace checks only, no personas"))
        me = self.me.user_name
        admin = self.is_admin()
        add(ST_RUN if admin else ST_STOP, "workspace admin",
            me if admin else f"{me} is not in 'admins': ask a workspace admin to run the lab (checklist item 4)")
        try:
            self.w.catalogs.get(cfg.catalog)
            add(ST_RUN, "catalog", f"{cfg.catalog} (schema {cfg.schema})")
            if lab_run:
                why = self.catalog_writers_check()
                if why:
                    add(ST_STOP, "catalog write access", why)
        except Exception as e:  # noqa: BLE001
            add(ST_STOP, "catalog", f"{cfg.catalog} is not readable: {first_line(e, 150)}")
        if warehouse_choice(self.source_dir) == "both":
            add(ST_STOP, "SQL warehouse choice", "two warehouse choices are active in this checkout: "
                + WORKFLOW_CONFLICT)
        dep = gen = None
        try:
            dep = self.deployment()
            add(ST_RUN, "installed target", f"{cfg.target} at {dep.root} ({len(dep.jobs)} jobs)")
            try:
                self.require_own_jobs(dep, sealed=False)
            except Stop as e:
                add(ST_STOP, "deployment jobs", e)
            try:
                self.require_deployed_files(dep)
            except Stop as e:
                add(ST_STOP, "deployed notebooks", e)
            gen = self.generation(dep)
        except Stop as e:
            add(ST_STOP, "installed target", e)
            dep = None
            if warehouse_choice(self.source_dir) == "created":
                why = lab_warehouse_check(self.w, admin, self.me)
                add(ST_STOP if why else ST_RUN, "SQL warehouse",
                    f"the lab's own warehouse (warehouse/lab_created.yml) can't be created: {why}" if why else
                    f"Deploy creates the lab's own warehouse {lab_warehouse_name(cfg.prefix, cfg.target)} "
                    "(serverless, 2X-Small, auto-stop 10 min)")
        if dep is not None:                    # the deployment's own warehouse (bundle variable); never picked here
            try:
                self.warehouse()
                add(ST_RUN, "SQL warehouse", f"{self._wh[1]} [{self._wh[0]}]: the deployment's warehouse_id")
            except Stop as e:
                add(ST_STOP, "SQL warehouse", e)
        acc = ""
        if lab_run:
            try:
                acc = self.account_id()
            except Stop as e:
                add(ST_STOP, "account_id", e)
            if not acc:
                add(ST_STOP, "account_id", "required for the lab target (personas are account identities): Account "
                    "console > your profile menu")
            if dep is not None and acc:
                rep["personas"] = self._persona_plan(dep, add)
            add(ST_RUN, "run-time bindings", "USE SCHEMA and table grants, EXECUTE and the clinicians' rate limit on "
                f"{self.names['chat']}, run_as of the persona jobs, CAN_READ on the notebooks")
            if self._wh is not None:
                why = self.warehouse_acl_check()
                add(ST_STOP if why else ST_RUN, "warehouse access",
                    f"{why}: deploy with a warehouse you manage (warehouse_id), or ask its owner" if why else
                    f"CAN_USE on {self._wh[0]} for the persona groups (added only where absent; removed by uninstall)")
                if dep is not None and not why:
                    for st_, detail in self.receipted_acl_plan(dep):
                        add(st_, "redeployed access", detail)
        if dep is not None:                    # also on a fresh install: the first seal needs a confirmed preview
            try:
                prop = self.proposed_inventory(dep)
            except Stop as e:
                prop = {"state": "missing", "detail": str(e), "delta": [], "refused": [], "sha256": None}
            ist, idetail = prop["state"], prop["detail"]
            rep["inventory"] = ist
            rep["proposed_inventory_sha"] = prop["sha256"]
            if is_legacy_seal((self.generation_record(dep) or {}).get("bundle_inventory") if gen else None):
                add(ST_STOP, "bundle inventory", UPGRADE_NOTE.replace("<target>", cfg.target))
            elif ist == "tampered":
                add(ST_STOP, "bundle inventory", f"{idetail}: an unexplained change; inspect the deployment folder")
            elif ist == "seq_only" and not prop["refused"]:
                add(ST_RUN, "bundle inventory", f"{idetail}: re-sealed without asking")
            elif ist == "seq_only":
                add(ST_STOP, "bundle inventory", "entries without a counterpart in the bundle source (never sealed, "
                    "manual review): " + "; ".join(prop["refused"]))
            elif ist in ("redeploy", "unsealed"):
                if prop["refused"]:
                    add(ST_STOP, "bundle inventory", "entries without a counterpart in the bundle source (never "
                        "re-sealed, manual review): " + "; ".join(prop["refused"]))
                elif ist == "unsealed":
                    add(ST_RUN, "bundle inventory", f"seal the initial inventory {prop['sha256'][:12]} after "
                        f"confirmation: {idetail} (every entry listed below)")
                else:
                    add(ST_RUN, "bundle inventory", f"re-seal inventory {prop['sha256'][:12]} after confirmation: "
                        f"{idetail}")
                rep["inventory_delta"] = prop["delta"]
            elif ist == "missing":
                add(ST_MANUAL, "bundle inventory", f"{idetail}: uninstall will leave the deployment folder for review")
        if dep is not None:
            st_, detail = self.dashboard_check(dep)
            add(st_, "results dashboard", detail)
        for key, (n, why) in self.endpoints().items():
            add(ST_RUN if n else ST_SKIP, ENDPOINT_TESTS[key], f"{n} ({why})" if n else why)
        try:
            from checks import ENFORCE_GATEWAY_KEY
            v = self.w.workspace_settings_v2.get_public_workspace_setting(ENFORCE_GATEWAY_KEY).as_dict()
            on = ((v.get("effective_boolean_val") or v.get("boolean_val") or {}).get("value"))
            if on and lab_run:
                add(ST_SKIP, "V-01, V-02, S-01, F-02", "Enforce Unity Gateway is on: legacy serving routes are disabled")
        except Exception:  # noqa: BLE001 - informational only
            pass
        plan = run_plan(cfg.run_suite)
        if dep is not None:
            try:
                resume, done = self.resume_point(dep, gen)
            except Stop as e:
                resume, done = None, set()
                add(ST_STOP, "suite", e)
            rep["resume"] = resume
            add(ST_RUN, "suite", f"resume {resume} (finished: {', '.join(sorted(done)) or 'none'})" if resume
                else "start a new suite")
            add(ST_RUN, "steps", " -> ".join(s_ for s_, _ in pending_steps(plan, done)))
        if lab_run:
            add(ST_RUN, "evidence", f"one run of {self.names['jobs']['lab_evidence']} about {EVIDENCE_DELAY_H} h after "
                "the suite (O-01 … O-03, G-04 PENDING until then); uninstall removes the schedule")
            try:
                ra = _v(self.w.settings.restrict_workspace_admins.get().restrict_workspace_admins.status)
            except Exception:  # noqa: BLE001
                ra = None
            add(ST_MANUAL, "identity policy", "confirm with your identity team: checklist in docs/workspace-setup.md "
                f"(IdP clean-up jobs, lab identities allowed); {restrict_admins_note(ra)}")
        acct = self.account_inventory_check()
        add(*acct)
        add(ST_MANUAL, "manual steps", f"{', '.join(m for m, _, _ in self.manual_steps_index()) or 'M-01 … M-14'} "
            "(docs/manual-steps.md): never block the run, listed again with the results")
        rep["rows"] = rows
        rep["blockers"] = [r for r in rows if r[0] == ST_STOP]
        rep["root"] = dep.root if dep is not None else None
        if not echo:
            self.log(f"preflight re-checked ({cfg.target} target, {cfg.full_schema}): {len(rep['blockers'])} STOP "
                     "rows")
            return rep
        self.log(f"PREFLIGHT ({cfg.target} target, {cfg.full_schema}, prefix {cfg.prefix}): nothing changed\n"
                 + render_table(rows))
        rep["token"] = self.issue_token("preflight", rep)
        if rep.get("inventory_delta"):
            self.log(f"Bundle inventory change, every entry ({len(rep['inventory_delta'])}); confirming run re-seals "
                     f"exactly inventory {rep['proposed_inventory_sha']}:")
            self.display([{"change": c, "path": p_, "sealed": a_ or "-", "live": b_ or "-"}
                          for c, p_, a_, b_ in rep["inventory_delta"]])
        return rep

    def _persona_plan(self, dep: Deployment, add) -> str:
        """'bound' (personas already bound: the step is skipped), 'manual' (bind the provided identities) or 'create'
        (create / reuse per name); adds the table rows."""
        try:
            st = self.store(dep)
            receipts = {}
            if st.open(create=False):
                try:
                    self.personas(st)
                    add(ST_RUN, "personas", "already bound for this deployment: step skipped")
                    return "bound"
                except Stop:
                    receipts = {(r["kind"], r["role"]): r for r in st.receipts() if r["state"] == "active"}
        except Stop as e:
            add(ST_STOP, "personas", f"identity store: {e}")
            return "stop"
        if self.cfg.manual_app_ids:
            add(ST_RUN, "personas", "bind the provided identities (manual_app_ids / manual_groups; never deleted)")
            return "manual"
        ids = persona_identities(self.cfg.persona_prefix)
        acts = {}
        for kind, scim, names in (("service_principal", "ServicePrincipals", ids["service_principals"]),
                                  ("group", "Groups", ids["groups"])):
            for role, n in names.items():
                try:
                    act, why = decide_identity(self.account_lookup(scim, n), receipts.get((kind, role)), n)
                except Exception as e:  # noqa: BLE001
                    act, why = "unknown", first_line(e, 120)
                acts.setdefault(act, []).append(n if act in ("create", "reuse") else f"{n}: {why}")
        if acts.get("refuse") or acts.get("unknown"):
            add(ST_STOP, "personas", "; ".join(acts.get("refuse", []) + acts.get("unknown", [])) +
                " (use another prefix, or the manual_app_ids / manual_groups fallback)")
            return "stop"
        add(ST_RUN, "personas", "; ".join(f"{k} {', '.join(v)}" for k, v in sorted(acts.items())))
        return "create"

    def trusted_writers(self) -> set:
        """Who may hold write privileges where the lab keeps its records: you, and the catalog's owner only if its name
        resolves unambiguously to one user or one service principal and no group has it (resolve_owner). A catalog owner can always write in its catalog whatever the
        grants say (like a metastore admin), so refusing it would only rule out every catalog you don't own. A group
        owner is not trusted: every other member of it could write. Cached per run."""
        if getattr(self, "_trusted", None) is None:
            trusted = {self.me.user_name}
            try:
                owner = str(self.w.catalogs.get(self.cfg.catalog).owner or "")
            except Exception as e:  # noqa: BLE001 - unknown owner: trust nobody else
                owner, why = "", f"the owner of {self.cfg.catalog} can't be read ({first_line(e, 100)})"
            else:
                kind, why = resolve_owner(self.w, owner) if owner else (None, f"{self.cfg.catalog} has no owner")
                if kind in ("user", "service_principal"):
                    trusted.add(owner)
            self._trusted, self._owner_refusal = trusted, why
        return self._trusted

    def owner_refusal(self) -> str | None:
        """None if the catalog's owner resolved unambiguously to one user or service principal, else why it is
        refused. Checked on its own: a group owner can write without any explicit grant showing up."""
        self.trusted_writers()
        return getattr(self, "_owner_refusal", "the catalog owner wasn't verified")

    def catalog_writers_check(self) -> str | None:
        """lab target: None if only the caller can write in the catalog (directly or inherited), else why not. The lab's
        manifest (what uninstall may delete) and its identity receipts live in the lab schema, so nobody else may be
        able to write there; schema privileges inherit from the catalog."""
        try:
            eff = self.api("GET", f"{UC}/effective-permissions/catalog/{self.cfg.catalog}")
        except Exception as e:  # noqa: BLE001
            return f"can't read the effective permissions of {self.cfg.catalog} ({first_line(e, 120)})"
        others = unexpected_writers(eff, self.trusted_writers())
        refused = self.owner_refusal()
        if not others and not refused:
            return None
        who = sorted({o.split(":")[0] for o in others})
        found = (f"{len(who)} other principal(s) can write in {self.cfg.catalog} (MODIFY / MANAGE / ALL PRIVILEGES, "
                 f"directly or inherited), e.g. {', '.join(who[:3])}" if who else "")
        owner = f"its owner isn't trusted: {refused}" if refused else ""
        return (f"{'; '.join(x for x in (found, owner) if x)}. The lab's manifest and identity receipts must be "
                "writable only by you and a catalog owner that is exactly one user or service principal: use a catalog "
                "nobody else can write (a metastore admin can create one for the lab). The audit target has no such "
                "records and works here")

    def manual_steps_index(self) -> list:
        try:
            with open(os.path.join(self.docs_dir, "manual-steps.md")) as f:
                return manual_index(f.read())
        except OSError:
            return []

    # ---- confirmation by a report shown earlier in the same session (the notebooks) --------------
    def issue_token(self, kind: str, rep: dict) -> str:
        """Register a report this runner just showed; the notebooks pass it back to the next cell as the
        confirmation evidence (take_shown). Only this runner instance knows its tokens: a report from an earlier
        session, another runner or a hand-made dict is never accepted."""
        tok = uuid.uuid4().hex
        self._shown[tok] = (kind, shown_digest(kind, rep))
        return tok

    def take_shown(self, kind: str, rep, fresh=None):
        """Accept `rep` as confirmation only if this runner showed it (its token, single use) and the fresh report
        (fresh() -> dict, called only for a valid token) still says the same (shown_digest). Else NotConfirmed /
        Stop: nothing was changed."""
        cell = {"preflight": "preflight", "uninstall plan": "plan", "evidence check": "check"}[kind]
        tok = rep.get("token") if isinstance(rep, dict) else None
        if not tok or tok not in self._shown or self._shown[tok][0] != kind:
            raise NotConfirmed(f"no {kind} shown by this notebook session: run the {cell} cell (after the detect "
                               "cell), review it, then this cell. Nothing was changed.")
        want = self._shown.pop(tok)[1]
        fresh = fresh() if fresh is not None else None
        if fresh is not None and shown_digest(kind, fresh) != want:
            raise Stop(f"what the {kind} showed has changed since (now: {json.dumps(shown_digest(kind, fresh))[:600]})"
                       f": nothing was changed. Run the {cell} cell again and review it.")

    def require_confirmation(self, what: str):
        """Nothing is changed unless the caller confirmed the preflight table (shell prompt; the notebooks confirm with
        the report their earlier cell showed instead, see take_shown)."""
        ok = self.confirm(f"{what}: make the changes listed above?") if self.confirm else self.cfg.confirm
        if not ok:
            raise NotConfirmed(f"{what} not confirmed: nothing was changed. Review the table above, then confirm "
                               "(shell: answer y; notebook: run the preflight / plan cell, then the next cell) and run again.")

    # ---- personas ----------------------------------------------------------------------------
    def setup_personas(self) -> dict:
        self.require_admin()
        st = self.store(create_generation=True)
        st.open(create=True)
        self.mark_generation(st.dep, "personas")
        self.ensure_steps_table()           # the step log exists (empty) from the first identity change on
        if self.cfg.manual_app_ids:
            return self._manual_personas(st)
        try:
            return self._automated_personas(st)
        except Refused as e:
            self.log(manual_steps(self.cfg, self.me.user_name, str(e)))
            raise Stop(f"automated persona setup refused at '{e.step}': {e.error}. Follow the manual steps above.")

    def _automated_personas(self, st: IdentityStore) -> dict:
        from databricks.sdk.service.iam import ComplexValue
        ids = persona_identities(self.cfg.persona_prefix)
        receipts = {(r["kind"], r["role"]): r for r in st.receipts() if r["state"] == "active"}
        me = self.me.user_name
        # 1. decide every name BEFORE creating anything
        plan, refuse = {}, []
        for kind, scim, names in (("service_principal", "ServicePrincipals", ids["service_principals"]),
                                  ("group", "Groups", ids["groups"])):
            for role, n in names.items():
                try:
                    found = self.account_lookup(scim, n)
                except Exception as e:  # noqa: BLE001
                    raise (Refused(f"look up {n} (account SCIM read)", first_line(e, 200)) if is_denied(e) else e)
                act, x = decide_identity(found, receipts.get((kind, role)), n)
                plan[(kind, role)] = (act, x, n)
                if act == "refuse":
                    refuse.append(x)
        if refuse:
            raise Stop("Refusing (nothing created):\n  " + "\n  ".join(refuse))
        apps, sp_ids, group_ids = {}, {}, {}
        # 2. service principals: workspace SCIM create = account SP + workspace assignment
        for p in PERSONAS:
            act, x, n = plan[("service_principal", p)]
            if act == "create":
                try:
                    sp = self.w.service_principals.create(
                        display_name=n, external_id=identity_marker(n),
                        entitlements=[ComplexValue(value="workspace-access"), ComplexValue(value="databricks-sql-access")])
                except Exception as e:  # noqa: BLE001
                    raise (Refused(f"create service principal {n}", first_line(e, 200)) if is_denied(e) else e)
                st.add_receipt("service_principal", p, n, sp.id, sp.application_id,
                               {"confirmed_absent_before": True, "marker": identity_marker(n),
                                "marker_in_create_response": getattr(sp, "external_id", None) == identity_marker(n),
                                "created_by": me, "created_at": str(now()), "via": "workspace SCIM"})
                self.prove_identity("service_principal", sp.id, "created by this run (receipt)")
                self.prove_identity("app", sp.application_id, "created by this run (receipt)")
                self.log(f"created service principal {n} (receipt recorded)")
                acc = retry(lambda n=n: self.account_lookup("ServicePrincipals", n), sleep=self.sleep,
                            ok=lambda r: len(r) == 1)
                if not acc or str(acc[0].get("id")) != str(sp.id) or acc[0].get("applicationId") != sp.application_id:
                    raise Stop(f"{n}: the account view doesn't show the identity just created (id {sp.id})")
                sp_ids[p], apps[p] = str(sp.id), sp.application_id
                origin = "created"
            else:
                sp_ids[p], apps[p] = str(x["id"]), x["applicationId"]
                origin = "created" if x.get("_origin") != "marked" else "marked"
                self.prove_identity("service_principal", sp_ids[p], f"reused: {origin} (decide_identity)")
                self.prove_identity("app", apps[p], f"reused: {origin} (decide_identity)")
                self._ensure_entitlements(sp_ids[p], n)
                self.log(f"reusing service principal {n} ({origin})")
            st.set_binding("service_principal", p, n, sp_ids[p], apps[p], origin)
        # 3. account groups through the proxy
        for role in GROUP_ROLES:
            act, x, n = plan[("group", role)]
            if act == "create":
                try:
                    g = self.api("POST", f"{ACCOUNT_SCIM}/Groups",
                                 body={"schemas": [GROUP_SCHEMA], "displayName": n, "externalId": identity_marker(n)})
                except Exception as e:  # noqa: BLE001
                    raise (Refused(f"create account group {n}", first_line(e, 200)) if is_denied(e) else e)
                st.add_receipt("group", role, n, g["id"], "",
                               {"confirmed_absent_before": True, "marker": identity_marker(n),
                                "marker_in_create_response": (g or {}).get("externalId") == identity_marker(n),
                                "created_by": me, "created_at": str(now()), "via": "account SCIM proxy"})
                self.log(f"created account group {n} (receipt recorded)")
                group_ids[role], origin = str(g["id"]), "created"
                self.prove_identity("group", g["id"], "created by this run (receipt)")
            else:
                group_ids[role] = str(x["id"])
                origin = "created" if x.get("_origin") != "marked" else "marked"
                self.prove_identity("group", group_ids[role], f"reused: {origin} (decide_identity)")
                self.log(f"reusing account group {n} ({origin})")
            st.set_binding("group", role, n, group_ids[role], "", origin)
        # 4. membership
        for p, roles in PERSONA_GROUPS.items():
            for role in roles:
                self._add_member(group_ids[role], sp_ids[p], ids["groups"][role], ids["service_principals"][p])
        # 5. workspace assignment of the groups (the SPs were assigned by the workspace create)
        for role in GROUP_ROLES:
            self.require_identity("group", group_ids[role])
            try:
                retry(lambda gid=group_ids[role]: self.api(
                    "PUT", f"/api/2.0/preview/permissionassignments/principals/{gid}", body={"permissions": ["USER"]}),
                    tries=6, sleep=self.sleep)
            except Exception as e:  # noqa: BLE001
                raise (Refused(f"assign {ids['groups'][role]} to the workspace", first_line(e, 200)) if is_denied(e) else e)
        # 6. Service Principal User role for the caller (to set run_as)
        for p in PERSONAS:
            self._grant_sp_user(apps[p], ids["service_principals"][p])
        self.log("personas ready: " + json.dumps({"service_principals": ids["service_principals"],
                                                    "groups": ids["groups"]}, indent=1))
        return {"apps": apps, "groups": dict(ids["groups"])}

    def _ensure_entitlements(self, scim_id, n):
        self.require_identity("service_principal", scim_id)
        from databricks.sdk.service.iam import Patch, PatchOp, PatchSchema
        try:
            self.w.service_principals.patch(scim_id, schemas=[PatchSchema.URN_IETF_PARAMS_SCIM_API_MESSAGES_2_0_PATCH_OP],
                                            operations=[Patch(op=PatchOp.ADD, path="entitlements", value=[
                                                {"value": "workspace-access"}, {"value": "databricks-sql-access"}])])
        except Exception as e:  # noqa: BLE001
            raise (Refused(f"entitlements for {n}", first_line(e, 200)) if is_denied(e) else e)

    def _add_member(self, gid, sp_id, gname, spname):
        self.require_identity("group", gid)
        self.require_identity("service_principal", sp_id)
        body = {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "add", "path": "members", "value": [{"value": sp_id}]}]}

        def members():
            g = self.api("GET", f"{ACCOUNT_SCIM}/Groups/{gid}") or {}
            return {str(m.get("value")) for m in g.get("members") or []}
        try:
            if sp_id in members():
                return
            retry(lambda: self.api("PATCH", f"{ACCOUNT_SCIM}/Groups/{gid}", body=body), tries=6, sleep=self.sleep)
        except Exception as e:  # noqa: BLE001
            raise (Refused(f"add {spname} to {gname}", first_line(e, 200)) if is_denied(e) else e)
        if sp_id not in retry(members, sleep=self.sleep, ok=lambda m: sp_id in m):
            raise Stop(f"{spname} is not shown as a member of {gname} after the PATCH")
        self.log(f"member: {spname} -> {gname}")

    def _grant_sp_user(self, app, spname):
        self.require_identity("app", app)
        from databricks.sdk.service.iam import GrantRule, RuleSetUpdateRequest
        acc = self.account_id()
        if not acc:
            raise Stop("account_id is needed to grant the Service Principal User role")
        rs_name = f"accounts/{acc}/servicePrincipals/{app}/ruleSets/default"
        who = f"users/{self.me.user_name}"
        acp = self.w.account_access_control_proxy

        def grant():
            rs = acp.get_rule_set(name=rs_name, etag="")
            rules = list(rs.grant_rules or [])
            if any(r.role == SP_USER_ROLE and who in (r.principals or []) for r in rules):
                return "held"
            rules.append(GrantRule(role=SP_USER_ROLE, principals=[who]))
            acp.update_rule_set(name=rs_name, rule_set=RuleSetUpdateRequest(name=rs_name, etag=rs.etag, grant_rules=rules))
            return "granted"
        try:
            state = retry(grant, tries=8, sleep=self.sleep)
        except Exception as e:  # noqa: BLE001
            raise (Refused(f"Service Principal User role on {spname}", first_line(e, 200)) if is_denied(e) else e)
        self.log(f"Service Principal User on {spname} for {self.me.user_name}: {state}")

    def _workspace_group(self, gname):
        """The group as the workspace sees it (no account SCIM read needed). Must be an ACCOUNT group."""
        found = [g for g in self.w.groups.list(filter=f'displayName eq "{gname}"') if g.display_name == gname]
        if len(found) != 1:
            return None, f"{len(found)} workspace-visible groups named {gname}"
        g = found[0]
        rtype = getattr(getattr(g, "meta", None), "resource_type", None)
        if rtype not in (None, "Group"):
            return None, f"{gname} is a {rtype} (workspace-local), not an account group"
        return g, ""

    def _manual_personas(self, st: IdentityStore) -> dict:
        """Bind provided identities. Receipts are never touched; values must be distinct; works without any account
        SCIM read (workspace SCIM shows assigned account identities)."""
        errs = manual_identity_errors(self.cfg.manual_app_ids, self.cfg.manual_groups)
        if errs:
            raise Stop("; ".join(errs))
        apps = dict(zip(PERSONAS, self.cfg.manual_app_ids))
        groups = dict(zip(GROUP_ROLES, self.cfg.manual_groups))
        resolved_sp, resolved_g = {}, {}
        for p, a in apps.items():
            sp = next(iter(self.w.service_principals.list(filter=f'applicationId eq "{a}"')), None)
            if not sp or (sp.application_id or "").lower() != a:
                raise Stop(f"manual_app_ids: no service principal with application ID {a[:8]}… is assigned to this workspace")
            resolved_sp[p] = sp
        if len({str(sp.id) for sp in resolved_sp.values()}) != len(PERSONAS):
            raise Stop("manual_app_ids resolve to fewer than three different service principals")
        for role, gname in groups.items():
            g, why = self._workspace_group(gname)
            if g is None:
                raise Stop(f"manual_groups: {why}")
            resolved_g[role] = g
        if len({str(g.id) for g in resolved_g.values()}) != len(GROUP_ROLES):
            raise Stop("manual_groups resolve to fewer than four different groups")
        for p, sp in resolved_sp.items():
            st.set_binding("service_principal", p, sp.display_name, sp.id, apps[p], "provided",
                           "manual_app_ids; never deleted by the lab")
            self.prove_identity("service_principal", sp.id, "provided (manual_app_ids, verified)")
            self.prove_identity("app", apps[p], "provided (manual_app_ids, verified)")
        for role, g in resolved_g.items():
            st.set_binding("group", role, g.display_name, g.id, "", "provided", "manual_groups; never deleted by the lab")
        self.log("bound the provided identities (never deleted by teardown; earlier receipts kept)")
        return {"apps": apps, "groups": groups}

    def personas(self, st: IdentityStore | None = None) -> dict:
        """{'apps': {persona: app ID}, 'groups': {role: group name}} from this binding's bindings."""
        st = st or self.store()
        if not st.open(create=False):
            raise Stop("no identity store for this deployment yet: `run` creates the personas first")
        b = st.bindings()
        apps = {r["role"]: r["application_id"] for r in b if r["kind"] == "service_principal"}
        groups = {r["role"]: r["display_name"] for r in b if r["kind"] == "group"}
        if set(apps) != set(PERSONAS) or set(groups) != set(GROUP_ROLES):
            raise Stop(f"personas not bound for this deployment ({len(apps)} service principals, {len(groups)} groups). "
                       "`run` creates them first.")
        return {"apps": apps, "groups": groups}

    # ---- run-time bindings -------------------------------------------------------------------
    def ensure_run_as(self, job_id: int, app: str, persona: str) -> str:
        app_id(app)
        if getattr(self.own_job(job_id), "run_as_user_name", None) == app:
            return "already bound"
        from databricks.sdk.service.jobs import JobRunAs, JobSettings
        self.job_write("update", job_id, new_settings=JobSettings(run_as=JobRunAs(service_principal_name=app)))
        retry(lambda: self.w.jobs.get(job_id).run_as_user_name, sleep=self.sleep, ok=lambda v: v == app)
        if self.w.jobs.get(job_id).run_as_user_name != app:
            raise Stop(f"run_as of job {job_id} ({persona}) is not the persona after the update")
        return "bound"

    def require_deployed_files(self, dep: Deployment, job_keys: list | None = None):
        """Every notebook the given jobs (default: all of the deployment's jobs) run must exist before any of them
        starts. After an uninstall, a CLI deploy that reuses its local bundle cache (.databricks/bundle/<target>)
        skips uploading files the cache still lists, and the jobs then fail on a missing notebook."""
        keys = list(job_keys) if job_keys is not None else sorted(dep.jobs)
        paths = []
        for k in keys:
            jid = dep.jobs.get(k)
            if not jid:
                raise Stop(f"the deployment has no {k} job")
            try:
                tasks = self.w.jobs.get(int(jid)).settings.tasks or []
            except Exception as e:  # noqa: BLE001
                raise Stop(f"couldn't read job {k} ({jid}): {first_line(e, 150)}")
            paths += [t.notebook_task.notebook_path for t in tasks if getattr(t, "notebook_task", None)
                      and t.notebook_task.notebook_path]
        missing = []
        for nb in sorted(set(paths)):
            try:
                self.w.workspace.get_status(ws_path(nb))
            except Exception as e:  # noqa: BLE001
                if not is_not_found(e):
                    raise Stop(f"couldn't check the deployment's notebook {nb}: {first_line(e, 150)}")
                missing.append(nb)
        if missing:
            raise Stop(f"the deployment's notebooks are missing ({', '.join(missing)}): its jobs can't run. Deploy "
                       "the bundle again with a fresh file sync (CLI: remove the local .databricks/bundle/<target> "
                       "folder first), then rerun.")

    def _source_object(self):
        root = self.deployment().source_root
        if not root:
            raise Stop("couldn't tell where the deployed notebooks live (no notebook path on the audit job)")
        info = self.w.workspace.get_status(ws_path(root))
        otype = {"REPO": "repos", "DIRECTORY": "directories"}.get(getattr(info.object_type, "value", str(info.object_type)))
        if not otype:
            raise Stop(f"{root} is a {info.object_type}, not a folder")
        return root, otype, str(info.object_id)

    def sp_direct_levels(self, otype, oid, app):
        """The SP's direct (non-inherited) permission levels on an object; None after a structured 404."""
        return self.principal_levels(otype, oid, "service_principal", app)

    def principal_levels(self, otype, oid, ptype, who):
        """A principal's direct (non-inherited) permission levels on an object; None after a structured 404."""
        try:
            acl = self.w.permissions.get(otype, oid).access_control_list or []
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return None
            raise
        return direct_levels(acl, ptype, who)

    def grant_warehouse_use(self, groups: dict, st: IdentityStore) -> list:
        """CAN_USE on the run's SQL warehouse for the persona groups (Genie, the DBSQL MCP test and the probes run SQL
        as the personas). Added only where the group has no direct entry yet, each with a before/after receipt that
        uninstall uses to remove exactly that entry. A bundle redeploy rewrites the warehouse ACL from the bundle's
        permissions and drops these entries: an entry with an active receipt for exactly this warehouse, group ID and
        level is then added again under that receipt (no second receipt). Any receipt for the entry that isn't active
        (deleted, unresolved, pending) stops the run before anything is written. Returns the groups newly added."""
        from databricks.sdk.service.iam import AccessControlRequest, PermissionLevel
        self.own_job(self.bound_dep().jobs.get("lab_audit"))    # the warehouse is this sealed job's warehouse_id
        wid = self.warehouse()
        receipts = st.receipts()
        added = []
        for role in WAREHOUSE_ROLES:
            g = groups[role]
            key = f"warehouses|{wid}|{role}"
            before = self.principal_levels("warehouses", wid, "group", g)
            if before is None:
                raise Stop(f"warehouse {wid} not found while granting CAN_USE")
            if before and not any(r.get("kind") == "acl" and r.get("role") == key for r in receipts):
                continue                                  # an entry the lab didn't add: kept as it is, not recorded
            named = groups_named(self.w, g)
            if len(named) != 1:
                raise Stop(f"{len(named)} workspace groups are named {g}: the CAN_USE entry can't be tied to one")
            gid = named[0][0]
            act, why = acl_grant_action(receipted_acl(receipts, key, gid), before, "CAN_USE")
            if act == "stop":
                raise Stop(f"CAN_USE on warehouse {wid} for {g}: {why}")
            if act in ("keep", "present"):
                continue
            self.w.permissions.update("warehouses", wid, access_control_list=[
                AccessControlRequest(group_name=g, permission_level=PermissionLevel.CAN_USE)])
            after = sorted(retry(lambda g=g: self.principal_levels("warehouses", wid, "group", g) or [],
                                 sleep=self.sleep, ok=lambda v: v == ["CAN_USE"]))
            if after != ["CAN_USE"]:
                raise Stop(f"CAN_USE on warehouse {wid} for {g} not visible as exactly CAN_USE (got {after})")
            if act == "restore":
                self.log(f"CAN_USE on warehouse {wid} for {g}: restored after redeploy (verified; existing receipt "
                         "kept)")
                continue
            st.add_receipt("acl", key, g, gid, "",
                           {"confirmed_absent_before": True, "before": [], "after": ["CAN_USE"], "level": "CAN_USE",
                            "principal_type": "group", "principal": g, "principal_id": gid,
                            "object": f"warehouse {wid}", "created_at": str(now())})
            added.append(g)
        return added

    def receipted_acl_plan(self, dep: Deployment) -> list:
        """Read only, for preflight: [(status, detail)] for every ACL receipt on the run's warehouse or notebook folder
        whose live entry a redeploy removed (run restores it under the receipt), or that run stops on (a receipt that
        isn't active, or an entry now at another level). [] when nothing differs or no identity store exists yet."""
        try:
            st = self.store(dep)
            if not st.open(create=False):
                return []
            receipts = [r for r in st.receipts() if r.get("kind") == "acl"]
            if not receipts:
                return []
            objects = {("warehouses", str(self.warehouse()))}
            try:
                _, otype, oid = self._source_object()
                objects.add((otype, oid))
            except Exception:  # noqa: BLE001 - the run's own CAN_READ step reports an unreadable folder
                pass
            out = []
            for rec in receipts:
                otype, oid, _ = rec["role"].split("|")
                if (otype, oid) not in objects:
                    continue
                ptype, who = acl_principal(rec)
                levels = self.principal_levels(otype, oid, ptype, who)
                if levels is None:
                    continue
                act, why = acl_grant_action(rec, levels, acl_level(rec))
                obj = f"warehouse {oid}" if otype == "warehouses" else f"the notebook folder ({otype} {oid})"
                if act == "restore" and self.acl_owner_check(rec):
                    out.append((ST_STOP, f"{acl_level(rec)} on {obj} for {who}: removed by a redeploy, but "
                                         f"{self.acl_owner_check(rec)}: not restored, manual review"))
                elif act == "restore":
                    out.append((ST_RUN, f"will restore {acl_level(rec)} removed by a redeploy on {obj} for {who} "
                                        "(existing receipt kept)"))
                elif act == "stop":
                    out.append((ST_STOP, f"{acl_level(rec)} on {obj} for {who}: {why}"))
            return out
        except Exception as e:  # noqa: BLE001 - preflight never raises for a finding
            return [(ST_STOP, f"couldn't compare the receipted ACL entries with the live ones: {first_line(e, 150)}")]

    def warehouse_acl_check(self) -> str | None:
        """None if the caller can manage the run's warehouse ACL (needed to grant the personas CAN_USE), else why not."""
        wid = self.warehouse()
        try:
            acl = self.w.permissions.get("warehouses", wid).access_control_list or []
        except Exception as e:  # noqa: BLE001
            return f"can't read the permissions of warehouse {wid} ({first_line(e, 120)})"
        if self.is_admin():
            return None
        mine = {getattr(p.permission_level, "value", str(p.permission_level)) for a in acl
                if getattr(a, "user_name", None) == self.me.user_name for p in (a.all_permissions or [])}
        if mine & {"CAN_MANAGE", "IS_OWNER"}:
            return None
        return f"you can't manage the permissions of warehouse {wid} (need CAN_MANAGE)"

    def grant_source_read(self, apps: dict, st: IdentityStore) -> list:
        """CAN_READ for each persona SP on the folder that holds the notebooks, with a before/after receipt. An entry
        with an active receipt for exactly this folder, application ID and level that a redeploy removed is added again
        under that receipt (no second receipt); a receipt that isn't active stops the run before anything is written.
        Returns the personas newly added."""
        from databricks.sdk.service.iam import AccessControlRequest, PermissionLevel
        self.own_job(self.bound_dep().jobs.get("lab_audit"))    # the folder of this sealed job's notebooks
        root, otype, oid = self._source_object()
        if otype == "jobs":
            self.own_job(oid)
        receipts = st.receipts()
        added = []
        for p, a in apps.items():
            key = f"{otype}|{oid}|{p}"
            before = self.sp_direct_levels(otype, oid, a) or []
            act, why = acl_grant_action(receipted_acl(receipts, key, a), before, "CAN_READ")
            if act == "stop":
                raise Stop(f"CAN_READ on {root} for {p}: {why}")
            if act in ("keep", "present"):
                continue                                  # keep: a direct entry that isn't the lab's, not recorded
            self.w.permissions.update(otype, oid, access_control_list=[
                AccessControlRequest(service_principal_name=a, permission_level=PermissionLevel.CAN_READ)])
            after = sorted(retry(lambda a=a: self.sp_direct_levels(otype, oid, a) or [], sleep=self.sleep,
                                 ok=lambda v: v == ["CAN_READ"]))
            if after != ["CAN_READ"]:
                raise Stop(f"CAN_READ on {root} for {p} not visible as exactly CAN_READ (got {after})")
            if act == "restore":
                self.log(f"CAN_READ on {root} for {p}: restored after redeploy (verified; existing receipt kept)")
                continue
            st.add_receipt("acl", key, a, a, a,
                           {"confirmed_absent_before": True, "before": [], "after": ["CAN_READ"], "object": root,
                            "created_at": str(now())})
            added.append(p)
        return added

    # ---- jobs --------------------------------------------------------------------------------
    def run_job(self, key: str, params: dict) -> dict:
        jid = int(self.deployment().jobs[key])
        defined = {p.name for p in (self.own_job(jid).settings.parameters or [])}
        jp = job_parameters(defined, params)
        started = self.job_write("run_now", jid, job_parameters=jp)
        run_id = getattr(getattr(started, "response", None), "run_id", None) or getattr(started, "run_id", None)
        deadline = time.time() + JOB_TIMEOUT.get(key, 1800)
        run = self.w.jobs.get_run(run_id)
        self.log(f"{key} ({self.names['jobs'][key]}): run {run_id} {run.run_page_url}")
        while True:
            life = getattr(run.state.life_cycle_state, "value", str(run.state.life_cycle_state))
            if life in ("TERMINATED", "SKIPPED", "INTERNAL_ERROR"):
                break
            if time.time() > deadline:
                self.w.jobs.cancel_run(run_id)
                return {"run_id": run_id, "state": "TIMEOUT", "url": run.run_page_url, "message": "timed out"}
            self.sleep(POLL_S)
            run = self.w.jobs.get_run(run_id)
        res = getattr(run.state.result_state, "value", None) if run.state.result_state else None
        msg = (run.state.state_message or "")[:300]
        error = ""
        if res != "SUCCESS":
            try:
                error = (self.w.jobs.get_run_output(run.tasks[0].run_id).error or "")[:1500]
            except Exception:  # noqa: BLE001
                error = ""
        self.log(f"{key}: {life} {res or ''} {msg} {error[:200]}")
        return {"run_id": run_id, "state": res or life, "url": run.run_page_url, "message": msg, "error": error,
                "run": run}

    def steps_table(self) -> str:
        return f"{self.cfg.full_schema}.{STEPS_T}"

    def ensure_steps_table(self):
        t = self.steps_table()
        if self.tables.exists(t):
            if self.tables.props(t).get(KIND_PROP) != "steps":
                raise Stop(f"{t} exists but wasn't created by this runner: not used")
            self._steps_ok = True
            return
        self.tables.create(t, STEPS_COLS, "GenAI governance lab: runner step log", {KIND_PROP: "steps"})
        self._steps_ok = True

    def record_step(self, run_id, step, key, job_run_id, state, detail=""):
        if not self._steps_ok:                     # the step log's runner marker, verified (or created) first
            self.ensure_steps_table()
        dep = self.deployment()
        self.tables.insert(self.steps_table(), {"run_id": run_id, "step": step, "job_key": key,
                                                "job_run_id": str(job_run_id or ""), "state": state,
                                                "detail": str(detail)[:1000], "ts": now().isoformat(),
                                                "generation": self._gen.get(dep.root, "")})

    def done_steps(self, run_id) -> set:
        if not self.tables.exists(self.steps_table()):
            return set()
        rows = self.tables.rows(self.steps_table(), {"run_id": run_id})
        return {s for s, st in latest_states(rows).items() if st == "SUCCESS"}

    def deployed_param_default(self, key: str, param: str) -> str:
        jid = self.deployment().jobs.get(key)
        if not jid:
            return ""
        for p in self.w.jobs.get(int(jid)).settings.parameters or []:
            if p.name == param:
                return p.default or ""
        return ""

    def base_params(self, suite: str, groups: dict | None) -> dict:
        g = groups or {}
        ep = {k: n for k, (n, _) in self.endpoints().items()}
        return {"suite_run_id": suite, "warehouse_id": self.warehouse(), "vs_endpoint": ep.get("vs_endpoint", ""),
                "agent_endpoint": ep.get("agent_endpoint", ""), "ka_endpoint": ep.get("ka_endpoint", ""),
                "approved_builders": list_param((), self.deployed_param_default("lab_audit", "approved_builders"),
                                                g.get("clinicians", "")),
                "cleartext_groups": list_param((), self.deployed_param_default("lab_audit", "cleartext_groups"),
                                               g.get("pii_readers", "")),
                "clinicians_group": g.get("clinicians"), "pii_readers_group": g.get("pii_readers"),
                "all_facilities_group": g.get("all_facilities"), "outsiders_group": g.get("outsiders")}

    def record_guard_skips(self, persona: str, reason: str, suite: str) -> int:
        """Trusted SKIP rows (written by the runner, not by the wrongly-running job) for a refused persona job."""
        rows = guard_skip_rows(persona, reason, suite, load_catalogue())
        t = f"{self.cfg.full_schema}.test_results"
        dep = self.deployment()
        for r in rows:
            self.guarded_results_insert(dep, t, {c: r[c] for c in RESULTS_COLS})  # typed: layer INT, ts TIMESTAMP
        return len(rows)

    def run_suite_for(self, dep: Deployment) -> str:
        """The suite this run runs (audit | demo): the requested run mode, which the deployment must support."""
        if self.cfg.run_suite == "demo" and dep.mode != "demo":
            raise Stop("LAB runs need the lab install; this is the audit install (it runs AUDIT only)")
        return self.cfg.run_suite

    def keep_mode(self, dep: Deployment, label: str | None = None):
        """keep(run_id) for resume_decision / finished_suite: suites of one run mode (default: this run's)."""
        modes = (self.generation_record(dep) or {}).get("suite_modes") or {}
        default = "LAB" if dep.mode == "demo" else "AUDIT"
        want = label or self.cfg.run_label
        return lambda run_id: suite_mode_label(modes, run_id, default) == want

    def resume_point(self, dep: Deployment, gen: str | None = None) -> tuple:
        """(unfinished suite of this run mode and generation to resume, its finished steps) or (None, set())."""
        gen = gen if gen is not None else self.generation(dep)
        t = self.steps_table()
        if not gen or not self.tables.exists(t):
            return None, set()
        if self.tables.props(t).get(KIND_PROP) != "steps":
            raise Stop(f"{t} exists but wasn't created by this runner: not used")
        return resume_decision(self.tables.rows(t), run_plan(self.cfg.run_suite), gen, self.keep_mode(dep))

    # ---- the run register (suite_runs: one row per run) ---------------------------------------
    def evolve_register(self, dep: Deployment):
        """Add the register columns a suite_runs table of an earlier version lacks (additive only, after the sealed
        table ID check); a column with another type stops the run (nothing written)."""
        full = f"{self.cfg.full_schema}.suite_runs"
        want = {c.split()[0]: c.split()[1].lower() for c in SUITE_RUNS_COLS.split(", ")}
        if not self.tables.exists(full):
            raise Stop(f"{full} doesn't exist: no run register yet")
        self.require_sealed_results_ids(dep)
        live = self.tables.columns(full)
        bad = [f"{c} is {live[c]}, expected {t}" for c, t in want.items() if c in live and live[c] != t]
        if bad:
            raise Stop(f"{full} has incompatible columns ({'; '.join(bad)}): the run register isn't written")
        missing = [f"{q(c)} {t.upper()}" for c, t in want.items() if c not in live]
        if missing:
            ids = json.loads(self.sealed_results_ids(dep))
            try:
                verify_sealed_table_id(full, ids, self.w)
            except RuntimeError as e:
                raise Stop(str(e)) from e
            self.tables.add_columns(full, ", ".join(missing))
            self.log(f"run register: added {len(missing)} column(s) to {full}")

    def git_commit(self) -> str | None:
        """The commit the runner runs from, where known: the Git folder's head (Repos API) or the checkout's. Reads
        only. A Git folder reports object_type REPO (under /Repos) or DIRECTORY with is_git_folder true (elsewhere in
        the workspace); the SDK's ObjectInfo drops is_git_folder, so the status is read from the REST API."""
        src = self.source_dir
        try:
            if src.startswith("/Workspace/"):
                info = self.api("GET", "/api/2.0/workspace/get-status", query={"path": ws_path(src)}) or {}
                if is_git_folder_status(info):
                    return str(self.w.repos.get(int(info["object_id"])).head_commit_id or "") or None
                return None
            import subprocess
            out = subprocess.run(["git", "-C", src, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
            return out.stdout.strip() or None if out.returncode == 0 else None
        except Exception:  # noqa: BLE001 - informational
            return None

    def register_start(self, dep: Deployment, suite: str):
        """The run's register row, written before the first job starts (a resumed run keeps its start time)."""
        full = f"{self.cfg.full_schema}.suite_runs"
        inv = self.live_inventory(dep.root) or {}
        wid = self.warehouse()
        try:
            wname = str(getattr(self.w.warehouses.get(wid), "name", "") or wid)
        except Exception:  # noqa: BLE001
            wname = wid
        row = {"mode": self.cfg.run_label, "status": "RUNNING", "run_by": self.me.user_name,
               "started_from": self.started_from, "bundle_seq": inv.get("seq"), "git_commit": self.git_commit(),
               "warehouse": wname, "display_timezone": display_zone(dep.display_timezone) or "UTC"}
        # Always written (UTC when unusable), also on a resumed run: the dashboard uses the latest run's zone as is.
        if not dep.display_timezone:
            self.log("run register: the deployed audit job has no display_timezone (deploy again to set it); the "
                     "dashboard shows UTC")
        elif not display_zone(dep.display_timezone):
            self.log(f"run register: display_timezone {dep.display_timezone!r} is not a time zone ID such as "
                     "Asia/Singapore or UTC; recorded as UTC, the dashboard shows UTC")
        row = {k: v for k, v in row.items() if v is not None}    # unknown stays NULL (no untyped NULL parameter)
        if self.tables.rows(full, {"run_id": suite}):
            self.guarded_results_update(dep, full, {"run_id": suite}, row)
        else:
            self.guarded_results_insert(dep, full, {"run_id": suite, "started_at": now(), **row,
                                                    **register_counts({})})

    def refresh_register_counts(self, dep: Deployment, suite: str):
        """The register counts of a run, read again (after its evidence run filled the PENDING results)."""
        counts = summarize_results(self.result_rows(suite))["counts"]
        self.guarded_results_update(dep, f"{self.cfg.full_schema}.suite_runs", {"run_id": suite},
                                    register_counts(counts))

    def register_end(self, dep: Deployment, suite: str, status: str):
        """Complete the register row: finished_at (UTC), status, counts (from this run's results)."""
        full = f"{self.cfg.full_schema}.suite_runs"
        try:
            counts = summarize_results(self.result_rows(suite))["counts"]
        except Exception as e:  # noqa: BLE001 - the row still records the end of the run
            self.log(f"run register: counts not read ({first_line(e, 120)})")
            counts = {}
        self.guarded_results_update(dep, full, {"run_id": suite},
                                    {"finished_at": now(), "status": status, **register_counts(counts)})

    def run(self, resume_id: str = "", shown: dict | None = None) -> str:
        """preflight -> confirm -> (lab: personas) -> suite steps -> (lab: evidence schedule) -> results.
        shown (RUN notebook): the preflight report the preflight cell displayed in this session. It is the
        confirmation: accepted only without STOP rows, only once, and only if a fresh preflight still says the same
        (same deployment, inventory state and checksum, rows and resume point); any re-seal is bound to its checksum."""
        if shown is not None:
            if isinstance(shown, dict) and shown.get("blockers"):
                raise Stop("the preflight shown above has STOP rows; nothing was changed. Fix them, then run the "
                           "preflight cell again:\n  " + "\n  ".join(f"{i}: {d}" for _, i, d in shown["blockers"]))
            self.take_shown("preflight", shown, fresh=lambda: self.preflight(echo=False))
            pf = shown
        else:
            pf = self.preflight()
        if pf["blockers"]:
            raise Stop("preflight found blockers (STOP rows above); nothing was changed:\n  "
                       + "\n  ".join(f"{i}: {d}" for _, i, d in pf["blockers"]))
        if shown is None:
            self.require_confirmation("run" + (f" (and re-seal bundle inventory {pf['proposed_inventory_sha']})"
                                               if pf.get("inventory") in ("redeploy", "unsealed") else ""))
        self.require_admin()
        dep = self.deployment()
        mode = self.run_suite_for(dep)
        self.require_own_jobs(dep, sealed=False)   # every job is the bound root's (the seal below is not yet there)
        self.require_deployed_files(dep, [k for _, k in run_plan(mode)])
        # The (first) seal comes before any other change, bound to the checksum preflight showed: a deployment record
        # that changed after the preview stops the run here, with nothing sealed and nothing else done.
        if pf.get("inventory") in ("redeploy", "unsealed", "seq_only"):
            self.generation(dep)
            self.generation(dep, create=True)
            self.reseal_inventory(dep, "first seal confirmed with run" if pf["inventory"] == "unsealed" else
                                  "redeploy confirmed with run" if pf["inventory"] == "redeploy" else
                                  "deployed again with identical content",
                                  confirmed_sha=pf.get("proposed_inventory_sha"))
        # from here every change is proven by the SEALED inventory, not by the raw bundle state
        self.require_all_sealed(dep)
        self.require_own_jobs(dep)
        st = ident = None
        if mode == "demo":
            if pf.get("personas") != "bound":
                self.setup_personas()
            st = self.store(dep)
            ident = self.personas(st)
        self.generation(dep)              # verify an existing record is bound to this deployment
        self.generation(dep, create=True)
        before = self.generation_record(dep) or {}
        if not resume_id:
            resume_id = self.resume_point(dep)[0] or ""
        suite = resume_id or new_suite_id()
        retry = bool(resume_id or any(a.get("action") == "run" for a in before.get("actions", [])))
        self.record_results_absence(dep)
        if mode == "demo":
            self.record_inference_absence(dep)   # before any request can reach the model service
        sealed = self.create_and_seal_results_tables(dep, retry=retry)
        self.ensure_steps_table()
        self.mark_generation(dep, "run", suite)
        self.update_generation(dep, lambda r: r.setdefault("suite_modes", {}).__setitem__(suite, self.cfg.run_label))
        self.evolve_register(dep)
        self.register_start(dep, suite)
        notes = []
        try:
            self._run_steps(dep, mode, suite, resume_id, ident, st, sealed)
        except Exception:
            self.register_end(dep, suite, "FAILED")
            raise
        if mode == "demo":
            self.schedule_evidence(dep, suite, ident, sealed, notes)
            self.seal_inference_table(dep)       # it often appears only after the last step
        self.register_end(dep, suite, "SUCCESS")
        self.results(dep=dep, suite=suite)
        for n in notes:
            self.log(f"[manual] {n}")
        return suite

    def _run_steps(self, dep, mode, suite, resume_id, ident, st, sealed: str) -> str:
        plan = run_plan(mode)
        done = self.done_steps(suite) if resume_id else set()
        todo = pending_steps(plan, done)
        self.log(f"== suite run {suite} ({self.cfg.run_label} run on the {dep.target} install); steps: {[s for s, _ in plan]}; "
                 f"running: {[s for s, _ in todo]}")
        if resume_id and not todo:
            self.log("nothing left to run for this suite")
            return suite
        params = self.base_params(suite, ident["groups"] if ident else None)
        params["sealed_table_ids"] = sealed
        params["sealed_chat_service"] = self.sealed_chat_service(dep) if mode == "demo" else ""   # lab_setup only
        params["mode"] = "lab" if mode == "demo" else "audit"      # lab_audit's job parameter (AUDIT on a lab install)
        params["account_inventory"] = "shell" if self.account is not None else ""
        jobs = persona_jobs(self.w, dep) if mode == "demo" else {}
        if mode == "demo":
            added = self.grant_source_read(ident["apps"], st)
            self.log(f"notebook read access for the personas: {len(added)} added")
            wadded = self.grant_warehouse_use(ident["groups"], st)
            self.log(f"CAN_USE on warehouse {self.warehouse()} for the persona groups: {len(wadded)} added")
        for step, key in todo:
            p = dict(params)
            persona = key[len("lab_persona_"):] if key.startswith("lab_persona_") else None
            if persona:
                app = ident["apps"][persona]
                self.log(f"run_as {persona}: {self.ensure_run_as(jobs[persona], app, persona)}")   # every run
                p["expected_principal"] = app
            r = self.run_job(key, p)
            self.record_step(suite, step, key, r["run_id"], r["state"], r.get("error") or r.get("message", ""))
            if mode == "demo":
                self.seal_inference_table(dep)   # the first time it appears: its UC table ID, before anything else
            if r["state"] == "SUCCESS":
                if key == "lab_audit" and self.account is not None:
                    self.write_account_inventory(dep, suite)
                continue
            if persona and GUARD_MARK in (r.get("error") or ""):
                reason = (r["error"].split(GUARD_MARK, 1)[1].strip(" :") or "wrong identity")[:500]
                n = self.record_guard_skips(persona, f"persona job refused to run: {reason}", suite)
                raise Stop(f"{key} refused to run as the wrong identity ({reason}); the runner recorded {n} SKIP "
                           f"result(s). Fix run_as, then run again: it resumes suite {suite} ({r['url']})")
            raise Stop(f"{key} ended {r['state']}; later steps (collect, audit) were not run. Fix it, then run again: "
                       f"it resumes suite {suite} at this step ({r['url']})")
        self.log(f"== done: suite {suite}.")
        return suite

    # ---- account inventory (shell only; read-only) -------------------------------------------------
    def org_workspace_id(self) -> str:
        """The workspace's ID as the workspace itself reports it (X-Databricks-Org-Id), never a profile setting: the
        account inventory must describe exactly this workspace."""
        r = self.w.api_client.do("GET", "/api/2.0/preview/scim/v2/Me", response_headers=["X-Databricks-Org-Id"])
        v = str((r or {}).get("X-Databricks-Org-Id") or "")
        if not v.isdigit():
            raise Stop("the workspace didn't report its ID (X-Databricks-Org-Id)")
        return v

    def account_inventory_check(self) -> tuple:
        """(preflight status, item, detail) of the account inventory: the profile must be an account login of a
        person (never a service principal) whose account contains this workspace."""
        item = "account inventory"
        ids = ", ".join(inv.ACCOUNT_CHECKS)
        if self.account is None:
            return (ST_MANUAL, item, f"{ids} recorded as not_collected (account items need an account login: "
                    "./lab run --account-profile <profile>)")
        why = inv.account_profile_problem(self.account.config)
        if why:
            return ST_STOP, item, f"--account-profile: {why}"
        try:
            ws = self.org_workspace_id()
            got = inv.ReadOnly(self.account.api_client).get(
                f"/api/2.0/accounts/{self.account.config.account_id}/workspaces/{ws}")
        except Exception as e:  # noqa: BLE001
            return ST_STOP, item, f"--account-profile: couldn't read this workspace in the account ({first_line(e, 150)})"
        why = inv.workspace_match(got, self.host)
        if why:
            return ST_STOP, item, f"--account-profile: {why}"
        return (ST_RUN, item, f"{ids}: read-only (GET only) from the account profile after the audit job; workspace "
                f"{ws} found in the account")

    def write_account_inventory(self, dep: Deployment, suite: str):
        """Collect the account items (GET only) and write their summary rows and detail rows, each write after the
        sealed table ID check. A failed collection is recorded (not_collected), never fatal for the run."""
        st, _, why = self.account_inventory_check()
        if st != ST_RUN:
            results = {tid: (inv.not_collected_records(tid, why), "not collected") for tid in inv.ACCOUNT_CHECKS}
        else:
            self.log(f"account inventory: collecting {', '.join(inv.ACCOUNT_CHECKS)} (read-only)")
            results = inv.AccountInventory(self.account, self.org_workspace_id(), self.host).collect()
        self.write_inventory(dep, suite, results, "shell")

    def write_inventory(self, dep: Deployment, suite: str, results: dict, collected_by: str):
        cat = load_catalogue()
        res_t, det_t = f"{self.cfg.full_schema}.test_results", f"{self.cfg.full_schema}.{inv.DETAIL_TABLE}"
        ts = now()
        detail = []
        for tid, (records, headline) in results.items():
            text, ev = inv.summary(tid, records, headline=headline, collected_by=collected_by)
            meta = cat.get(tid, {})
            self.guarded_results_insert(dep, res_t, {
                "run_id": suite, "test_id": tid, "layer": int(meta.get("layer", 0)), "title": meta.get("title", tid),
                "persona": "admin", "status": "INFO", "expected": "", "observed": text[:2000],
                "evidence": json.dumps(ev, default=str)[:8000], "doc_url": meta.get("doc", ""), "ts": ts})
            detail += inv.detail_rows(suite, tid, records, collected_by, ts=ts)
        for i in range(0, len(detail), 500):
            self.guarded_results_insert_many(dep, det_t, inv.DETAIL_TABLE_COLS, detail[i:i + 500])
        self.log(f"account inventory: {len(results)} summary row(s), {len(detail)} detail row(s) written")

    def guarded_results_insert_many(self, dep: Deployment, full: str, columns: str, rows: list):
        """Insert many rows into a protected results table in one statement, after the same just-in-time UC identity
        check as guarded_results_insert."""
        table = full.rsplit(".", 1)[-1]
        if table not in AUDIT_RESULT_TABLES:
            raise Stop(f"{full} isn't a protected results table: write blocked")
        ids = json.loads(self.sealed_results_ids(dep))
        if table not in ids:
            raise Stop(f"{full} has no sealed table ID for this generation: write blocked")
        try:
            verify_sealed_table_id(full, ids, self.w)
        except RuntimeError as e:
            raise Stop(str(e)) from e
        self.tables.insert_many(full, columns, rows)

    def detail_rows(self, suite: str | None = None) -> list:
        """Inventory detail rows of one run (all runs: None), oldest first; [] if the table doesn't exist."""
        t = f"{self.cfg.full_schema}.{inv.DETAIL_TABLE}"
        if not self.tables.exists(t):
            return []
        rows = self.tables.rows(t, {"run_id": suite} if suite else None)
        return sorted(rows, key=lambda r: (str(r.get("run_id")), str(r.get("test_id")), int(r.get("seq") or 0)))

    # ---- results dashboard (a bundle resource: resources/results.dashboard.yml) ------------------
    def dashboard_check(self, dep: Deployment) -> tuple:
        """(preflight status, detail) of the bundle's results dashboard: deployed, and bound to the deployment's
        warehouse. Never blocks the run (./lab results and the RUN notebook show the same rows)."""
        did = (dep.dashboards or {}).get("lab_results")
        if not did:
            return ST_MANUAL, "the deployment has no lab_results dashboard (deployed by an earlier version?): deploy again"
        try:
            d = self.w.lakeview.get(did)
        except Exception as e:  # noqa: BLE001
            return ST_MANUAL, f"bundle dashboard {did} not readable ({first_line(e, 120)})"
        wh = str(getattr(d, "warehouse_id", "") or "")
        want = self._wh[0] if self._wh else str(dep.warehouse_id or "")
        if wh != want:
            return ST_MANUAL, f"bundle dashboard {did} is bound to warehouse {wh or '(none)'}, not {want}: deploy again"
        return ST_RUN, f"{getattr(d, 'display_name', '') or did} (bundle resource {did}, warehouse {wh})"

    def dashboard_url(self, dep: Deployment) -> str | None:
        did = (dep.dashboards or {}).get("lab_results")
        return f"{self.host}/dashboardsv3/{did}/published" if did else None

    def _walk(self, root: str) -> list:
        """[(path, object type, resource_id)] of everything under root (depth first), via the Workspace API."""
        out, todo = [], [root]
        while todo:
            folder = todo.pop()
            for o in self._ls(folder):
                t = str(_v(getattr(o, "object_type", "")) or "")
                out.append((o.path, t, getattr(o, "resource_id", None)))
                if t == "DIRECTORY":
                    todo.append(o.path)
        return out

    def deployment_record(self, root: str) -> dict | None:
        """The bundle's own record of this deployment (state/deployment.json), None if missing or not JSON."""
        text = self._read_optional(f"{root}/state/deployment.json", "bundle deployment record")
        try:
            return json.loads(text) if text is not None else None
        except ValueError:
            return None

    def state_resources(self, root: str) -> dict | None:
        """{kind: {resource key: ID}} (INVENTORY_KINDS) the bundle state in <root>/state recorded; None if no state is
        readable."""
        for f, kw in (("resources.json", "resources"), ("terraform.tfstate", "tfstate")):
            text = self._read_optional(f"{root}/state/{f}", "bundle state")
            if text is None:
                continue
            try:
                st = parse_bundle_state(**{kw: json.loads(text)})
            except ValueError:
                return None
            return {k: st[k] for k in INVENTORY_KINDS}
        return None

    def live_inventory(self, root: str) -> dict | None:
        """The deployment record's inventory plus the bundle state's dashboards and SQL warehouses; None if either isn't
        readable (then nothing can be proven)."""
        doc = self.deployment_record(root)
        if inventory_from(doc) is None:
            return None
        res = self.state_resources(root)
        return None if res is None else inventory_from(doc, res)

    def inventory_status(self, dep: Deployment, gen_rec: dict | None = None) -> tuple:
        """(state, detail, live inventory): the sealed inventory of this generation vs the live deployment record."""
        rec = gen_rec if gen_rec is not None else (self.generation_record(dep) or {})
        live = self.live_inventory(dep.root)
        state, detail = inventory_change(rec.get("bundle_inventory"), live)
        return state, detail, live

    def source_kind_of(self, source_dir: str | None):
        """How the source-counterpart check classifies a path: the Workspace API for a source in the workspace
        (Git folder), the file system for a local checkout. Decided by where the runner runs, not by the path
        alone: on macOS a local home folder is /Users/<me>/..., too."""
        return source_reader(source_dir, lambda rel: workspace_kind(self.w, source_dir, rel))

    def check_source(self, dep: Deployment) -> str | None:
        """The bundle source the runner runs from (Git folder or local checkout), for the source-counterpart check;
        None if the runner runs from inside the deployment folder (its synced copy proves nothing)."""
        src = ws_path(self.source_dir).rstrip("/")
        root = ws_path(dep.root).rstrip("/")
        return None if src == root or src.startswith(root + "/") else self.source_dir

    def proposed_inventory(self, dep: Deployment) -> dict:
        """What a re-seal would seal now: {state, detail, live, delta (complete), refused (no source counterpart)}."""
        state, detail, live = self.inventory_status(dep)
        delta = inventory_delta((self.generation_record(dep) or {}).get("bundle_inventory"), live) if live else []
        refused = source_mismatches(live["objects"], self.check_source(dep), self.source_kind_of(self.check_source(dep)),
                                    live) if live and state in (
            "redeploy", "unsealed", "seq_only") else []
        return {"state": state, "detail": detail, "live": live, "delta": delta, "refused": refused,
                "sha256": (live or {}).get("sha256")}

    def reseal_inventory(self, dep: Deployment, why: str, confirmed_sha: str | None = None,
                         by_install: bool = False) -> dict | None:
        """Seal the live deployment record's inventory into the generation record.
        * seq only (identical content): re-sealed, nothing to confirm.
        * a content change: only as an authorized redeploy (./lab install: by_install; or `run`, bound to the
          checksum preflight showed and the caller confirmed: if the live record no longer has exactly that
          checksum, STOP, nothing re-sealed), and only if every synced entry has a counterpart of the same type in
          the bundle source the runner runs from (entries without one: refused, even when confirmed).
        * same ID and seq with other content: never."""
        prop = self.proposed_inventory(dep)
        state, detail, live = prop["state"], prop["detail"], prop["live"]
        if not by_install and is_legacy_seal((self.generation_record(dep) or {}).get("bundle_inventory")):
            raise Unproven(f"not re-sealed: {UPGRADE_NOTE}")
        if state == "tampered":
            raise Stop(f"bundle inventory: {detail}. Not re-sealed: inspect the deployment folder")
        if state in ("ok", "missing"):
            # ok: nothing to seal. The sealed inventory was source-checked when it was sealed; it is not checked
            # against today's source, which may have moved on (a pulled update) without changing what is deployed.
            return live
        if state != "seq_only":                    # the first seal (unsealed) and every content change
            src = "the inventory ./lab install read right after its deploy" if by_install else "preflight"
            if not confirmed_sha:
                raise Stop(f"bundle inventory: sealing needs the checksum {src} showed; nothing sealed")
            if live["sha256"] != confirmed_sha:
                raise Stop(f"bundle inventory changed after {src} (expected {confirmed_sha[:12]}, now "
                           f"{live['sha256'][:12]}): nothing sealed. Run preflight again, review the complete list, "
                           "and confirm again")
        # every seal decision, seq-only included, re-checks the source counterparts
        refused = source_mismatches(live["objects"], self.check_source(dep), self.source_kind_of(self.check_source(dep)),
                                    live)
        if refused:
            raise Stop("bundle inventory not sealed: entries without a counterpart in the bundle source "
                       "(manual review):\n  " + "\n  ".join(refused))
        self.update_generation(dep, lambda r: (r.__setitem__("bundle_inventory", live), r.setdefault(
            "inventory_history", []).append({"sealed": live["sha256"], "why": why, "change": detail,
                                             "confirmed": confirmed_sha, "by": self.me.user_name, "at": str(now())})))
        self.log(f"bundle inventory re-sealed ({why}): {detail}")
        return live

    def installed_inventory(self) -> dict | None:
        """The live inventory of this target's deployment (None if not deployed yet or no record), read fresh."""
        self._dep, self._gen = None, {}
        try:
            dep = self.deployment()
        except NoDeployment:
            return None
        return self.live_inventory(dep.root)

    def reseal_after_install(self, deployed: dict | None, before: dict | None = None) -> str:
        """Called by ./lab install right after a successful deploy. Seals (first seal: creates the generation) or
        re-seals only the inventory THIS deploy produced: `deployed` is the deployment record read immediately after
        the deploy, `before` the one read before it. It must be the same deployment (ID) with an advanced seq, and the
        live record must still have exactly that checksum; the source-counterpart check applies."""
        why = deployed_by_this_install(before, deployed)
        if why:
            raise Stop(f"{why}: not sealed")
        dep = self.deployment()                     # found fresh by installed_inventory() right before
        self.generation(dep, create=True)
        live = self.reseal_inventory(dep, "./lab install", confirmed_sha=deployed["sha256"], by_install=True)
        return f"inventory {deployed['sha256'][:12]} sealed ({len((live or {}).get('objects') or {})} objects)"

    def _ls(self, folder: str) -> list:
        try:
            return list(self.w.workspace.list(ws_path(folder)))
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return []
            raise Stop(f"can't list {folder}: {first_line(e, 150)}")

    # ---- one-off evidence run ------------------------------------------------------------------
    def schedule_evidence(self, dep: Deployment, suite: str, ident: dict, sealed: str, notes: list):
        """Point <prefix>_evidence at this suite and schedule it once, ~24 h from now: two separate job updates, each
        verified by reading the job back. Only the LATEST suite has a scheduled evidence run; scheduling replaces a
        pending one for an earlier suite (warned). The schedule is recorded in the generation record only once it
        reads back as set; uninstall removes it first. Never blocks the run: anything that didn't verify becomes a
        note pointing at the `evidence` action."""
        key = "lab_evidence"
        jid = dep.jobs.get(key)
        job_name = self.names["jobs"][key]
        fallback = "tomorrow, run `./lab evidence` (Git folder: the EVIDENCE notebook) for this suite"
        if not jid:
            notes.append(f"{job_name} isn't deployed: O-01 … O-03 and G-04 stay PENDING")
            return
        try:                            # a job of another root stops the run (never a note); a read error is a note
            self.own_job(jid)
        except ForeignJob:
            raise
        except Stop as e:
            notes.append(f"{job_name} not scheduled for suite {suite} ({e}). {fallback[0].upper() + fallback[1:]}")
            return
        from databricks.sdk.service.jobs import CronSchedule, JobParameterDefinition, JobSettings, PauseStatus
        prior = (self.generation_record(dep) or {}).get("evidence_schedule") or {}
        replaces = bool(prior.get("suite") and prior["suite"] != suite and
                        str(prior.get("at") or "") > now().isoformat())
        at = evidence_at(now())
        cron = evidence_cron(at)
        values = {"evidence_run_id": suite, "persona_apps": ",".join(ident["apps"][p] for p in PERSONAS),
                  "sealed_table_ids": sealed}
        params_ok = sched_ok = False
        why = ""
        try:
            job = self.w.jobs.get(int(jid))
            params = [JobParameterDefinition(name=p.name, default=values.get(p.name, p.default or ""))
                      for p in (job.settings.parameters or [])]
            self.job_write("update", jid, new_settings=JobSettings(parameters=params))
            back = {p.name: p.default for p in (self.w.jobs.get(int(jid)).settings.parameters or [])}
            params_ok = all(back.get(k) == v for k, v in values.items())
            if not params_ok:
                why = "its parameters didn't read back as set"
        except ForeignJob:
            raise
        except Exception as e:  # noqa: BLE001
            why = f"setting its parameters failed: {first_line(e, 150)}"
        if params_ok:
            try:
                self.job_write("update", jid, new_settings=JobSettings(schedule=CronSchedule(
                    quartz_cron_expression=cron, timezone_id="UTC", pause_status=PauseStatus.UNPAUSED)))
                sch = getattr(self.w.jobs.get(int(jid)).settings, "schedule", None)
                sched_ok = bool(sch) and getattr(sch, "quartz_cron_expression", None) == cron and \
                    str(getattr(sch, "timezone_id", "")) == "UTC" and \
                    str(_v(getattr(sch, "pause_status", "")) or "") == "UNPAUSED"
                if not sched_ok:
                    why = "the schedule didn't read back as set"
            except ForeignJob:
                raise
            except Exception as e:  # noqa: BLE001
                why = f"the schedule was rejected: {first_line(e, 150)}"
        if sched_ok:
            if replaces:
                notes.append(f"the evidence run pending for the earlier suite {prior['suite']} ({prior.get('at')} UTC) "
                             f"was replaced: only the latest suite gets one. For {prior['suite']}, its results stay "
                             "PENDING")
            self.update_generation(dep, lambda r: r.__setitem__("evidence_schedule", {
                "job_id": str(jid), "suite": suite, "at": at.isoformat(), "cron": cron, "verified": True}))
            self.log(f"evidence: {job_name} scheduled once for {at:%Y-%m-%d %H:%M} UTC (suite {suite}; parameters "
                     "and schedule verified)")
            return
        # The prior verified record stays: this run never removed that schedule. Say what is live now.
        notes.append(f"{job_name} not scheduled for suite {suite} ({why}). Active now: "
                     f"{self.live_evidence_state(int(jid), prior)}. {fallback[0].upper() + fallback[1:]}"
                     + (f". Its parameters were verified to point at suite {suite}, so the job's Run now works too "
                        "until the next deploy" if params_ok else ""))

    def live_evidence_state(self, jid: int, prior: dict) -> str:
        """What the evidence job will actually do, read from the job now (schedule and the suite its parameters name)."""
        try:
            st = self.w.jobs.get(jid).settings
        except Exception as e:  # noqa: BLE001
            return f"unknown (couldn't read the job: {first_line(e, 100)})"
        sch = getattr(st, "schedule", None)
        target = next((p.default for p in (st.parameters or []) if p.name == "evidence_run_id"), "") or "(none)"
        if not sch:
            return "no evidence run is scheduled"
        cron = getattr(sch, "quartz_cron_expression", None)
        if prior and cron == prior.get("cron"):
            return (f"the verified schedule ({prior.get('at')} UTC, recorded for suite {prior.get('suite')}); "
                    f"the job's parameters name suite {target}, so that run collects evidence for {target}")
        return f"a schedule the lab didn't verify ({cron}), for suite {target}"

    def latest_finished_suite(self, dep: Deployment) -> str | None:
        """The latest suite of this generation whose every step succeeded (the one an evidence run belongs to)."""
        gen = self.generation(dep)
        t = self.steps_table()
        if not gen or not self.tables.exists(t):
            return None
        return finished_suite(self.tables.rows(t), run_plan("demo"), gen, self.keep_mode(dep, "LAB"))

    def evidence_check(self, echo: bool = True) -> dict:
        """What `evidence` would do now (changes nothing): {suite, job, sealed_table_ids, personas} plus, when shown
        (echo), the token the EVIDENCE notebook's next cell passes back."""
        self.require_admin()
        dep = self.deployment()
        if dep.mode != "demo":
            raise Stop("the audit target has no evidence run (it has no personas)")
        self.require_all_sealed(dep)
        self.require_own_jobs(dep)
        self.require_deployed_files(dep, ["lab_evidence"])
        ident = self.personas()
        suite = self.latest_finished_suite(dep)
        if not suite:
            raise Stop("no finished suite in this deployment yet: run first")
        sealed = self.require_sealed_results_ids(dep)
        rep = {"suite": suite, "job": self.names["jobs"]["lab_evidence"], "sealed_table_ids": sealed,
               "personas": ",".join(ident["apps"][p] for p in PERSONAS), "root": dep.root}
        if echo:
            self.log(f"EVIDENCE: would run {rep['job']} now for suite {suite} (writes only its own evidence results)")
            rep["token"] = self.issue_token("evidence check", rep)
        return rep

    def evidence(self, shown: dict | None = None) -> dict:
        """Run <prefix>_evidence now for the latest finished suite, with that suite's persona application IDs and
        the generation's sealed table IDs (the fallback when the scheduled run didn't happen). shown (EVIDENCE
        notebook): the check its earlier cell displayed; it must still be the same suite and tables."""
        dep = self.deployment()
        if shown is not None:
            self.take_shown("evidence check", shown, fresh=lambda: self.evidence_check(echo=False))
            chk = shown
        else:
            chk = self.evidence_check()
            self.require_confirmation("evidence")
        r = self.run_job("lab_evidence", {"suite_run_id": new_suite_id(), "evidence_run_id": chk["suite"],
                                          "persona_apps": chk["personas"], "sealed_table_ids": chk["sealed_table_ids"]})
        if r["state"] != "SUCCESS":
            raise Stop(f"{self.names['jobs']['lab_evidence']} ended {r['state']} ({r['url']})")
        self.seal_inference_table(dep)
        try:                                               # the evidence results belong to that LAB run
            self.evolve_register(dep)
            self.refresh_register_counts(dep, chk["suite"])
        except Stop as e:                                  # the snapshot only: the dashboard counts live
            self.log(f"run register: counts of {chk['suite']} not refreshed ({first_line(e, 150)})")
        return self.results(dep=dep, suite=chk["suite"])

    def unschedule_evidence(self, dep: Deployment) -> str:
        jid = dep.jobs.get("lab_evidence")
        if not jid:
            return "no evidence job"
        job = self.own_job(jid, missing_ok=True)       # the root proof before the schedule is touched
        if job is None:
            return "evidence job already gone"
        if not getattr(job.settings, "schedule", None):
            return "no schedule"
        from databricks.sdk.service.jobs import JobSettings
        self.job_write("update", jid, new_settings=JobSettings(), fields_to_remove=["schedule"])
        if getattr(self.w.jobs.get(int(jid)).settings, "schedule", None):
            raise Stop(f"the evidence job {jid} still has a schedule after removing it")
        return "schedule removed (verified)"

    # ---- results -------------------------------------------------------------------------------
    def dashboard_json(self) -> dict:
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", "dashboards", "results.lvdash.json")) as f:
            return json.load(f)

    def result_rows(self, suite: str | None = None) -> list:
        """One run's results (the dashboard's `results` dataset): `suite`, else the latest finished run of this
        run's mode (AUDIT | LAB)."""
        if not self.tables.exists(f"{self.cfg.full_schema}.suite_runs"):
            raise Stop(f"no suite has run in {self.cfg.full_schema} yet (run first)")
        return self.sql.run(results_query(self.dashboard_json()), args=result_args(self.cfg.run_label, suite),
                            catalog=self.cfg.catalog, schema=self.cfg.schema)

    def all_result_rows(self) -> list:
        """The results of every run in the register (oldest first), each run with its own MISSING / PENDING rows."""
        t = f"{self.cfg.full_schema}.suite_runs"
        if not self.tables.exists(t):
            raise Stop(f"no suite has run in {self.cfg.full_schema} yet (run first)")
        runs = sorted(self.tables.rows(t), key=lambda r: str(r.get("started_at") or ""))
        return [row for r in runs for row in self.result_rows(r["run_id"])]

    def register_rows(self) -> list:
        t = f"{self.cfg.full_schema}.suite_runs"
        return self.tables.rows(t) if self.tables.exists(t) else []

    def results(self, dep: Deployment | None = None, suite: str | None = None, run_ref: str | None = None) -> dict:
        """One run's results: `suite` (the runner's own run), `run_ref` (./lab results --run), else the default run of
        this mode, as the dashboard picks it (results_heading)."""
        dep = dep or self.deployment()             # deployment and target are checked before anything is read
        if run_ref:
            suite = resolve_run(self.register_rows(), run_ref)
        rows = self.result_rows(suite)
        s = summarize_results(rows)
        s["rows"] = rows
        s["detail_rows"] = self.detail_rows(s["suite"]) if isinstance(s["suite"], str) else []
        self.display([{k: r.get(k) for k in ("test_id", "persona", "status", "expected", "observed", "title",
                                              "suite_run_id")} for r in rows])
        shown = (f"run {s['suite']}" if suite or not isinstance(s["suite"], str)
                 else results_heading(self.register_rows(), self.cfg.run_label, s["suite"]))
        self.log(f"{shown} "
                 f"({s.get('mode') or self.cfg.run_label} on the {self.cfg.target} install): "
                 + ", ".join(f"{k} {v}" for k, v in s["counts"].items()))
        self.log(f"MISSING ({len(s['missing'])}): {', '.join(s['missing']) or 'none'}")
        self.log(f"PENDING ({len(s['pending'])}): {', '.join(s['pending']) or 'none'}"
                 + (" (the scheduled evidence run fills these in)" if s["pending"] else ""))
        s["manual"] = manual_results(rows)
        if s["manual"]:
            self.log("MANUAL (never blocks the run; do these and record them in docs/evidence-template.md):")
            for tp, how in s["manual"]:
                self.log(f"  {tp}: {how}")
        idx = self.manual_steps_index()
        if idx:
            self.log("Manual steps (docs/manual-steps.md): " + "; ".join(f"{m} {c}" for m, c, _ in idx))
        sched = (self.generation_record(dep) or {}).get("evidence_schedule") or {}
        if dep.mode == "demo" and dep.jobs.get("lab_evidence"):
            # What the job will actually do, read now: the recorded suite alone can be stale (for example when a
            # later suite set the parameters but its schedule was rejected).
            s["evidence"] = self.live_evidence_state(int(dep.jobs["lab_evidence"]), sched)
            self.log(f"evidence (live): {s['evidence']}" + (f"; last verified schedule: {sched.get('at')} UTC for "
                                                            f"suite {sched.get('suite')}" if sched else ""))
        s["dashboard"] = self.dashboard_url(dep)
        if s["dashboard"]:
            self.log(f"dashboard: {s['dashboard']} (Refresh it if this run isn't listed yet: Lakeview caches results "
                     "for up to 24 hours)")
        return s

    # ---- export ------------------------------------------------------------------------------
    def export(self, dep: Deployment) -> dict:
        """Every run of the register (the run history goes with the tables at uninstall; this CSV remains)."""
        results = self.all_result_rows()
        if not results:
            raise Stop("the results query returned no rows; nothing to export")
        suites = sorted({r["suite_run_id"] for r in results if r.get("suite_run_id")})
        rows = export_rows(results, self.detail_rows())
        text = rows_csv(rows)
        folder = f"/Workspace/Users/{self.me.user_name}/{EXPORT_DIR}"
        base = f"{folder}/results-{self.cfg.full_schema}-{suites[0] if len(suites) == 1 else 'all-runs'}"
        out, n = base + ".csv", 1
        while self._exists(out):
            n += 1
            out = f"{base}-{n}.csv"
        digest = sha256(text)
        self.write_text(out, text)
        meta = {"workspace_id": self.workspace_id(), "deployment": dep.root, "catalog": self.cfg.catalog,
                "schema": self.cfg.schema, "suite_run_ids": suites, "rows": len(rows), "sha256": digest}
        self.write_text(out[:-4] + ".meta.json", json.dumps(meta, indent=1))
        if sha256(self.read_text(out)) != digest:
            raise Stop(f"export {out} doesn't match its checksum after writing")
        self.log(f"exported {len(rows)} rows (suite {suites}) to {out} (sha256 verified)")
        return {"path": out, "sha256": digest, "rows": len(rows), "suites": suites}

    def export_verified(self, exp: dict | None) -> bool:
        if not exp or not exp.get("path"):
            return False
        try:
            return sha256(self.read_text(exp["path"])) == exp.get("sha256")
        except Exception:  # noqa: BLE001
            return False

    def _exists(self, path) -> bool:
        try:
            self.read_text(path)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ---- teardown checkpoint -----------------------------------------------------------------
    def home_export_dir(self) -> str:
        return f"/Workspace/Users/{self.me.user_name}/{EXPORT_DIR}"

    def _slug(self) -> str:
        return binding_slug(self.workspace_id(), self.cfg)

    def checkpoint_paths(self, dep: Deployment, generation: str) -> list:
        """[deployment-folder copy, home-folder copy]; the home copy is named by binding AND generation."""
        return [f"{dep.root}/{RUNNER_DIR}/teardown_checkpoint.json",
                f"{self.home_export_dir()}/{checkpoint_file(self._slug(), generation)}"]

    def load_checkpoint(self, paths: list):
        """The first checkpoint that exists (unsealed). Missing only on a provable not-found; a present but unreadable
        or tampered one stops."""
        for p in paths:
            text = self._read_optional(p, "teardown checkpoint")
            if text is not None:
                return unseal(text, f"teardown checkpoint {p}")
        return None

    def save_checkpoint(self, cp: dict, dep: Deployment, root_too: bool = True):
        """The home-folder copy always; the deployment-folder copy only while that folder is still there. Once it is
        recorded as destroyed (or no longer exists), writing the copy would recreate the folder (seen live: a resumed
        uninstall left runner/teardown_checkpoint.json behind)."""
        cp["updated_at"] = str(now())
        text = seal(cp)
        folder_gone = f"bundle_folder:{dep.root}" in ((cp.get("phases") or {}).get("destroyed") or [])
        if root_too and not folder_gone:
            try:
                folder_gone = self._absent(lambda: self.w.workspace.get_status(ws_path(dep.root)))
            except Exception:  # noqa: BLE001 - unknown: keep writing the copy (it is only a duplicate)
                folder_gone = False
        root_path, home_path = self.checkpoint_paths(dep, cp["generation"])
        if root_too and not folder_gone:
            self.write_text(root_path, text)
        self.write_text(home_path, text)

    def home_checkpoints(self) -> list:
        """[(path, checkpoint)] of this binding's generation-named checkpoints in the home folder."""
        prefix = f"teardown-checkpoint-{self._slug()}-"
        out = []
        for p in sorted(self.list_dir(self.home_export_dir())):
            fn = posixpath.basename(p)
            if not (fn.startswith(prefix) and fn.endswith(".json")):
                continue                  # includes pre-generation checkpoints: never reused
            gen = fn[len(prefix):-len(".json")]
            cp = self.load_checkpoint([p])
            if cp is None:
                continue
            if cp.get("generation") != gen:
                raise Stop(f"teardown checkpoint {p} holds generation {cp.get('generation')!r}, not the {gen!r} in "
                           "its name: not trusted")
            out.append((p, cp))
        return out

    def _newer_generation(self, cp: dict) -> str | None:
        """Evidence that the deployment moved on after cp's generation: a generation record in its folder or receipts
        in its identity store with another generation. None if there is none."""
        d = Deployment(**cp["deployment"])
        text = self._read_optional(f"{d.root}/{RUNNER_DIR}/{GEN_FILE}", "generation record")
        if text is not None:
            g = unseal(text, "generation record").get("generation")
            if g != cp["generation"]:
                return f"the deployment folder {d.root} now has generation {g}"
        t = f"{self.cfg.full_schema}.{RECEIPTS_T}"
        if self.tables.exists(t):
            other = {r.get("generation") for r in self.tables.rows(t, {"binding": cp["binding"]})} - {cp["generation"]}
            if other:
                return f"{t} holds receipts of generation(s) {sorted(str(x) for x in other)}"
        return None

    def _teardown_context(self, apply: bool):
        """(deployment, checkpoint, generation).
        * Live deployment: its generation (created now for uninstall if it has none); only a checkpoint of that
          generation and binding is reused, anything else stops.
        * No deployment found any more (its jobs are already gone): resume the single unfinished checkpoint of this
          binding in the home folder, unless a newer generation exists; otherwise stop."""
        try:
            dep = self.deployment()
        except NoDeployment:
            open_all = [(p, cp) for p, cp in self.home_checkpoints() if not cp.get("complete")]
            open_cps = [(p, cp) for p, cp in open_all
                        if same_root((cp.get("deployment") or {}).get("root"), self.bound_root())]
            if not open_cps and open_all:
                raise Stop("unfinished teardown checkpoints exist only for other deployment roots ("
                           + ", ".join(f"{p}: {(cp.get('deployment') or {}).get('root')}" for p, cp in open_all)
                           + f"), not for {self.bound_root()}: none is resumed (manual review)")
            if not open_cps:
                raise
            if len(open_cps) > 1:
                raise Stop("several unfinished teardown checkpoints for this lab binding: "
                           + ", ".join(p for p, _ in open_cps) + ". Resolve by hand.")
            path, cp = open_cps[0]
            dep = Deployment(**cp["deployment"])
            if not same_root(dep.root, self.bound_root()):
                raise Stop(f"teardown checkpoint {path} is for {dep.root}, not {self.bound_root()}: not used")
            if cp.get("binding") != make_binding(self.account_id(), self.workspace_id(), dep.target, dep.root,
                                                 self.cfg, dep.mode):
                raise Stop(f"teardown checkpoint {path} belongs to another binding: not used")
            newer = self._newer_generation(cp)
            if newer:
                raise Stop(f"teardown checkpoint {path} (generation {cp['generation']}) is not resumed: {newer}")
            self._dep, self._resumed = dep, True
            self._gen[dep.root] = cp["generation"]
            self.log(f"deployment no longer discoverable; resuming teardown of generation {cp['generation']} from "
                     f"{path} ({dep.root})")
            return dep, cp, cp["generation"]
        gen = self.generation(dep, create=apply)
        binding = self.binding(dep)
        paths = self.checkpoint_paths(dep, gen) if gen else [f"{dep.root}/{RUNNER_DIR}/teardown_checkpoint.json"]
        cp = self.load_checkpoint(paths)
        why = checkpoint_reusable(cp, binding, gen)
        if why:
            raise Stop(f"the teardown checkpoint for {dep.root} is not reused: {why}. Inspect it (and remove it if it "
                       "is stale), then rerun.")
        others = [p for p, c in self.home_checkpoints() if c.get("generation") != gen and not c.get("complete")]
        if others:
            self.log("NOTE: unfinished teardown checkpoints of earlier generations (not used here; review them): "
                     + ", ".join(others))
        return dep, cp, gen

    # ---- teardown ----------------------------------------------------------------------------
    def bundle_resources(self, dep: Deployment, gen_rec: dict | None = None) -> list:
        """[(kind, id)] this deployment (bundle state) and the runner recorded, in deletion order. The audit job (used
        to find the deployment) is the last job, the deployment folder (holding the checkpoint) the very last item.
        The bundle's dashboard is trashed only if the sealed inventory also has its ID (see _destroy)."""
        cfg = self.cfg
        out = [("model_service", v) for v in dep.model_services.values() if v.startswith(cfg.full_schema + ".")]
        out += [("dashboard", v) for v in dep.dashboards.values()]
        out += [("runner_tables", cfg.full_schema)]
        for key in ("lab_tools", "lab"):
            v = dep.schemas.get(key)
            if v and v in (cfg.full_schema, cfg.tools_schema):
                out.append(("schema", v))
        out += [("job", v) for k, v in sorted(dep.jobs.items()) if k != "lab_audit"]
        if dep.jobs.get("lab_audit"):
            out.append(("job", dep.jobs["lab_audit"]))
        # the lab's own warehouse (choice B) after everything that runs SQL on it; an existing one is never listed
        out += [("sql_warehouse", v) for k, v in sorted((dep.sql_warehouses or {}).items()) if k == "lab_warehouse"]
        out.append(("bundle_folder", dep.root))
        return out

    def teardown(self, apply: bool) -> dict:
        self.require_admin()
        dep, cp, gen = self._teardown_context(apply)
        # every job the bundle state names is the bound root's own (or already gone), before the plan or any change:
        # the evidence schedule, the teardown job and the deletions all touch jobs
        self.require_own_jobs(dep, missing_ok=True, sealed=False)
        self._td_sealed = None
        if apply:
            # the sealed inventory as the checkpoint took it when this uninstall started (resume: the record may be
            # gone), else the generation record's (sealed by the confirmed plan, or by install / the first run)
            self._td_sealed = ((cp or {}).get("folder_inventory") or (cp or {}).get("bundle_inventory")
                               or (self.generation_record(dep) or {}).get("bundle_inventory") if gen else None)
            # under a previous-version seal only what it covers is checked (and removed); the rest is left
            self.require_all_sealed(dep, covered_only=True)
            if "jobs" in covered_kinds(self._td_sealed) or not is_legacy_seal(self._td_sealed):
                self.require_own_jobs(dep, missing_ok=True)
        dep_state = {k: getattr(dep, k, None) or {} for k in INVENTORY_KINDS}
        left = upgrade_unproven(dep_state, self._td_sealed if apply else self.sealed_inventory(dep))
        jobs_unproven = any(k == "jobs" for k, _, _ in left)
        plan_unsealed = False
        if not apply:
            # every entry of a kind the seal covers must match it, exactly like the removal checks (else STOP);
            # only kinds no seal covers yet (never sealed, or sealed by the previous version) wait for the seal the
            # confirmed uninstall makes of the inventory this plan shows
            sealed = self.sealed_inventory(dep)
            state = {k: getattr(dep, k, None) or {} for k in INVENTORY_KINDS}
            cov = covered_kinds(sealed) if sealed else ()
            bad = unsealed_entries({k: v for k, v in state.items() if k in cov}, sealed) if sealed else []
            if bad:
                raise Unproven("the bundle state doesn't match the sealed bundle inventory; nothing was changed "
                               "(manual review):\n  " + "\n  ".join(bad))
            plan_unsealed = bool(unsealed_entries(state, sealed))
        binding = self.binding(dep)
        if left:
            self.log(f"NOTE: {UPGRADE_NOTE.replace('<target>', self.cfg.target)}. Left for manual review: "
                     + ", ".join(f"{k} {key} ({v})" for k, key, v in left))
        groups = None
        st = self.store(dep) if dep.mode == "demo" else None
        store_ok = False
        if st is not None:
            ph = (cp or {}).get("phases") or {}
            # This uninstall already dropped the store (recorded in the sealed checkpoint, whose checksum was verified
            # when it was loaded): its receipts live on in that checkpoint, e.g. for service principals still waiting
            # for an account admin while a later step (the folder cleanup) failed.
            store_dropped = f"runner_tables:{self.cfg.full_schema}" in (ph.get("destroyed") or []) or \
                bool((cp or {}).get("identity_store_dropped"))
            try:
                store_ok = False if store_dropped else st.open(create=False, verify_protection=False)
            except Stop:
                if store_dropped_in_progress(cp, self.cfg.full_schema,
                                             {k: self.tables.exists(f) for k, f in st.full.items()}):
                    store_dropped = True             # proven by the sealed checkpoint, see store_dropped_in_progress
                elif ph.get("identities") != "done":
                    raise
            if store_dropped and ph.get("identities") != "done":
                self.log("the identity store was dropped earlier in this uninstall: the receipts of the sealed "
                         "checkpoint are used")
            if store_ok and st.untrusted:
                self.log("NOTE: the identity store can be written by others: no identity is deleted from its receipts")
        if store_ok and not st.untrusted:
            try:
                groups = self.personas(st)["groups"]
            except Stop:
                groups = None
        lab_groups = ",".join(groups[r] for r in ("clinicians", "pii_readers", "outsiders")) if groups else ""
        if not apply:
            report = {"apply": False, "generation": gen, "checkpoint": cp and cp.get("phases")}
            if left:
                report["left_for_manual_review"] = {"why": UPGRADE_NOTE.replace("<target>", self.cfg.target),
                                                    "resources": [f"{k} {key} ({v})" for k, key, v in left],
                                                    "deployment_folder": "kept (its bundle state lists them)"}
            if dep.mode == "demo" and dep.jobs.get("lab_teardown") and jobs_unproven:
                report["lab_teardown"] = "not run: the teardown job is unproven (previous-version seal); the sandbox " \
                                         "objects it would remove are left for manual review"
            elif dep.mode == "demo" and dep.jobs.get("lab_teardown") and plan_unsealed:
                # a job runs only on a sealed inventory: the confirmed uninstall seals the inventory shown below,
                # then runs the teardown job (it removes only what its own lab_manifest proves)
                report["lab_teardown"] = "dry run after the confirmed uninstall seals the inventory shown below"
            elif dep.mode == "demo" and dep.jobs.get("lab_teardown") and not (cp and cp["phases"].get("lab_teardown")):
                self.require_deployed_files(dep, ["lab_teardown"])
                proofs = (cp or {}).get("results_tables") or ((self.generation_record(dep) or {})
                                                              .get("results_tables") or {})
                report["lab_teardown"] = self._notebook_result(
                    self.run_job("lab_teardown", {"dry_run": "true", "lab_groups": lab_groups,
                                                  "sealed_table_ids": self.sealed_results_ids(dep, proofs)}))
            receipts = (st.receipts() if store_ok else (cp or {}).get("receipts", []))
            report["identities"] = [(r["kind"], r["display_name"], *self._receipt_decision(r))
                                    for r in receipts if r["state"] in OPEN_RECEIPT_STATES]
            if dep.mode == "audit":
                proofs = (cp or {}).get("results_tables") or ((self.generation_record(dep) or {}).get("results_tables")
                                                             or {})
                report["audit_results"] = self.audit_results_decisions(proofs)
            gen_rec = (self.generation_record(dep) or {}) if gen else {}
            report["bundle_resources"] = without_unproven(self.bundle_resources(dep, gen_rec), left, dep)
            if gen_rec.get("evidence_schedule"):
                report["evidence_schedule"] = f"removed first: {gen_rec['evidence_schedule'].get('at')} UTC"
            try:
                sealed = gen_rec.get("bundle_inventory") or {}
                ist, idetail, _ = self.inventory_status(dep, gen_rec)
                if ist == "unsealed":
                    prop = self.proposed_inventory(dep)
                    if not prop["refused"] and prop["live"]:
                        # never ran: the confirmed uninstall seals exactly this inventory first (every entry shown)
                        report["proposed_inventory_sha"] = prop["sha256"]
                        self.log(f"Bundle inventory, sealed when you confirm the uninstall ({prop['sha256']}), "
                                 f"every entry ({len(prop['delta'])}):")
                        self.display([{"change": c, "path": p_, "sealed": a_ or "-", "live": b_ or "-"}
                                      for c, p_, a_, b_ in prop["delta"]])
                        sealed, ist = prop["live"], "ok"
                    else:
                        idetail = "; ".join(prop["refused"]) or idetail
                dash = {str(v): None for v in (sealed.get("dashboards") or {}).values()}
                _, keep = folder_decisions(self._walk(dep.root), dep.root, sealed.get("objects") or {}, dash,
                                           sealed.get("dirs"))
                keep += [f"dashboard {v}: in the bundle state but not in the sealed inventory (never trashed)"
                         for v in (dep.dashboards or {}).values() if str(v) not in dash]
                if ist != "ok":
                    keep = [f"bundle inventory: {idetail}"] + keep
                report["deployment_folder"] = ("everything in it is the lab's: removed last" if not keep else
                                               {"kept for manual review (uninstall stops before the folder)": keep})
            except Stop as e:
                report["deployment_folder"] = f"not listable: {e}"
            report["personas"] = ("identities with a creation receipt are deleted (exact match only); provided or "
                                  "lab-marked ones without a receipt are kept") if dep.mode == "demo" else "none"
            self.log("UNINSTALL PLAN (nothing changed):\n" + json.dumps(report, indent=1, default=str))
            report["token"] = self.issue_token("uninstall plan", report)
            return report
        if dep.mode == "demo" and gen and not self._resumed:
            self.seal_inference_table(dep)        # first seen now (it appears asynchronously): before the copy below
        gen_rec = self.generation_record(dep) or {}
        resumed_cp = cp is not None                # a checkpoint of an earlier attempt of this uninstall
        cp = cp or {"version": 3, "binding": binding, "generation": gen, "deployment": dep.as_dict(), "phases": {},
                    "receipts": [], "bundle_resources": without_unproven(self.bundle_resources(dep, gen_rec), left, dep),
                    "bundle_inventory": gen_rec.get("bundle_inventory"),
                    "inference_table": gen_rec.get("inference_table"),
                    "generation_origin": {"by": gen_rec.get("created_by"), "at": gen_rec.get("created_at")},
                    "left_for_manual_review": [list(x) for x in left]}
        if "inference_table" not in cp:            # a checkpoint of an earlier version: no recorded ID, manual review
            cp["inference_table"] = None
        if not (cp.get("inference_table") or {}).get("table_id") and (gen_rec.get("inference_table") or {}).get(
                "table_id"):
            cp["inference_table"] = gen_rec["inference_table"]     # recorded since this uninstall first started
        if not (cp.get("generation_origin") or {}).get("by") and gen_rec.get("created_by"):   # an earlier version's
            cp["generation_origin"] = {"by": gen_rec.get("created_by"), "at": gen_rec.get("created_at")}
        if "results_tables" not in cp:
            cp["results_tables"] = (self.generation_record(dep) or {}).get("results_tables") or {}
        if resumed_cp and cp.get("left_for_manual_review") and self.recheck_manual_review(cp):
            self.save_checkpoint(cp, dep)          # resolved entries cleared, each with its live re-check recorded
        phases = cp["phases"]
        # 1. export (a verified checkpoint export is reused: the results tables may already be gone). A deployment
        #    generation that never ran a suite (neither results table exists) has nothing to export; anything else
        #    must export, or the teardown stops.
        if not (self.export_verified(cp.get("export")) or (cp.get("export") or {}).get("nothing_to_export")):
            if any(self.tables.exists(f"{self.cfg.full_schema}.{t}") for t in ("suite_runs", "test_results")):
                cp["export"] = self.export(dep)
            else:
                why = self.suite_may_have_run(dep, gen)
                if why:
                    raise Stop(f"results missing for a generation that ran ({why}); restore or confirm manually. "
                               "Nothing was removed.")
                cp["export"] = {"nothing_to_export": True, "note": "no suite ran in this deployment generation"}
                self.log("export: no suite ran in this deployment generation (generation record and step log show "
                         "no run; no results tables): nothing to export")
        phases["export"] = "done"
        if store_ok:
            cp["receipts"] = st.receipts()
        self.save_checkpoint(cp, dep)
        # 1b. the evidence job's one-off schedule, so it can't fire while the lab is being removed
        jobs_left = any(k == "jobs" for k, _, _ in (cp.get("left_for_manual_review") or []))
        if dep.mode == "demo" and phases.get("schedule") not in ("done", "left"):
            if jobs_left:                          # an unproven job is never touched, not even its schedule
                self.log("evidence schedule: not touched (the evidence job is unproven; manual review)")
                phases["schedule"] = "left"
            else:
                self.log(f"evidence schedule: {self.unschedule_evidence(dep)}")
                phases["schedule"] = "done"
            self.save_checkpoint(cp, dep)
        # 2. the deployment's own teardown job (manifest items)
        if dep.mode == "demo" and phases.get("lab_teardown") not in ("done", "left") and jobs_left:
            self.log("lab_teardown: not run (the teardown job is unproven); the sandbox objects are left for manual "
                     "review")
            phases["lab_teardown"] = "left"
            self.save_checkpoint(cp, dep)
        if dep.mode == "demo" and phases.get("lab_teardown") not in ("done", "left"):
            self.require_deployed_files(dep, ["lab_teardown"])
            r = self.run_job("lab_teardown", {"dry_run": "false", "lab_groups": lab_groups,
                                              "sealed_table_ids": self.sealed_results_ids(
                                                  dep, cp.get("results_tables") or {})})
            cp["lab_teardown"] = self._notebook_result(r)
            if r["state"] != "SUCCESS":
                self.save_checkpoint(cp, dep)
                raise Stop(f"lab_teardown ended {r['state']}: nothing else removed. Fix it, then uninstall again ({r['url']})")
            phases["lab_teardown"] = "done"
            self.save_checkpoint(cp, dep)
        # 2b. audit-only deployments: the results tables the audit job created (proven by UC table ID), resumable
        if dep.mode == "audit" and phases.get("audit_results") != "done":
            if "results_tables" not in cp:
                cp["results_tables"] = (self.generation_record(dep) or {}).get("results_tables") or {}
            manual = self.teardown_audit_results(cp)
            cp["audit_results_manual"] = manual
            if manual:
                phases["audit_results"] = "manual"
                self.save_checkpoint(cp, dep)
                raise Stop("audit results tables without exact creation proof are kept (manual review); nothing else "
                           "was removed:\n  " + "\n  ".join(manual) + "\nReview them, drop them by hand if they are "
                           "the lab's, then uninstall again.")
            phases["audit_results"] = "done"
            self.save_checkpoint(cp, dep)
        # 3. ACL entries and identities from the receipts (live store, or the checkpoint copy)
        pending = []
        if dep.mode == "demo" and phases.get("identities") != "done":
            unresolved = self.teardown_identities(st if store_ok else None, cp, pending)
            cp["identities_unresolved"] = unresolved
            cp["identities_pending_account_admin"] = pending
            if store_ok:
                cp["receipts"] = st.receipts()            # the states just recorded, kept with the checkpoint
            if unresolved:
                phases["identities"] = "unresolved"
                self.save_checkpoint(cp, dep)
                raise Stop(f"{len(unresolved)} receipt(s) unresolved and kept: {unresolved}. Schemas, jobs and the "
                           "checkpoint are kept; resolve them and uninstall again.")
            phases["identities"] = "pending_account_admin" if pending else "done"
            self.save_checkpoint(cp, dep)
        # 4. the deployment's bundle resources (only those its bundle state recorded)
        done = phases.setdefault("destroyed", [])
        for kind, rid in cp["bundle_resources"]:
            key = f"{kind}:{rid}"
            if key in done:
                continue
            if self._destroy(kind, rid, cp, st if store_ok else None) == LEFT:
                self.save_checkpoint(cp, dep)          # left for manual review (listed at the end), never removed
                continue
            done.append(key)
            if kind == "bundle_folder":
                # complete only after the folder is verifiably gone AND no identity waits for an account admin
                cp["complete"] = phases.get("identities", "done") == "done" or dep.mode != "demo"
                self.save_checkpoint(cp, dep, root_too=False)  # the root copy went with the folder; home copy remains
            else:
                self.save_checkpoint(cp, dep)
            self.log(f"deleted (verified): {kind} {rid}")
        if cp.get("left_for_manual_review"):
            # everything proven is gone; the rest was never touched. Not complete: the deployment folder (its bundle
            # state lists what is left) and this checkpoint are kept, so uninstall can resume once they are resolved
            self.save_checkpoint(cp, dep)
            why = cp.get("left_reasons") or {}
            upgrade = any(str(v) not in why for _, _, v in cp["left_for_manual_review"])
            raise Unproven("uninstall removed everything it can prove and left these for manual review (never "
                           "changed):\n  " + "\n  ".join(f"{k} {key} ({v})" + (f": {why[str(v)]}" if str(v) in why
                                                                                 else "")
                                                       for k, key, v in cp["left_for_manual_review"])
                           + (f"\n{UPGRADE_NOTE.replace('<target>', self.cfg.target)}." if upgrade else "")
                           + "\nThe deployment folder is kept; resolve these by hand, then run uninstall again.")
        if not cp.get("complete") and all(f"{k}:{r}" in done for k, r in cp["bundle_resources"]) and \
                phases.get("identities", "done") == "done":
            cp["complete"] = True                              # a resume that only had identities left
            self.save_checkpoint(cp, dep, root_too=False)
        if phases.get("identities") == "pending_account_admin":
            waiting = cp.get("identities_pending_account_admin") or []
            raise PendingAccountAdmin(
                "uninstall removed everything else, but these account service principals can only be deleted by an "
                "account admin (their workspace access is already removed):\n  " + "\n  ".join(waiting) +
                "\nAsk an account admin to delete them (Account console > User management > Service principals), then "
                "run uninstall again: it verifies each is gone (structured 404) and completes. The receipts are kept "
                "in the sealed uninstall checkpoint in your home folder.")
        self.log("UNINSTALL DONE:\n" + json.dumps({"export": cp["export"], "phases": phases, "inference_table_proof":
                                                    cp.get("inference_table_proof")}, indent=1, default=str))
        return {"export": cp["export"], "phases": phases, "lab_teardown": cp.get("lab_teardown"),
                "inference_table_proof": cp.get("inference_table_proof"),
                "identities_unresolved": cp.get("identities_unresolved", [])}

    def uninstall(self, shown: dict | None = None) -> dict:
        """The plan first (changes nothing), then confirmation, then the removal. A deployment that never ran has
        no sealed inventory yet: the plan shows the initial one and its checksum, and the confirmed uninstall seals
        exactly that one (else STOP) before anything is removed. shown (UNINSTALL notebook, `confirm` widget true):
        the plan its plan cell displayed in this session; it is the confirmation, used once, and the removal stops
        if the deployment's resources or its inventory checksum differ from what it showed."""
        if shown is not None:
            def fresh():
                dep_, _, gen_ = self._teardown_context(apply=False)
                return {"bundle_resources": self.bundle_resources(dep_, (self.generation_record(dep_) or {})
                                                                  if gen_ else {}),
                        "proposed_inventory_sha": self.proposed_inventory(dep_)["sha256"]
                        if shown.get("proposed_inventory_sha") else None, "generation": gen_}
            self.take_shown("uninstall plan", shown, fresh=fresh)
            plan = shown
        else:
            plan = self.teardown(apply=False)
        sha = plan.get("proposed_inventory_sha")
        if shown is None:
            self.require_confirmation("uninstall" + (f" (and seal bundle inventory {sha})" if sha else ""))
        if sha:
            dep = self.deployment()
            self.generation(dep, create=True)
            self.reseal_inventory(dep, "initial inventory confirmed with uninstall", confirmed_sha=sha)
        return self.teardown(apply=True)

    def suite_may_have_run(self, dep: Deployment, gen: str | None) -> str | None:
        """None only with POSITIVE evidence that no suite ran in this generation: its generation record exists and
        records no run, and the runner's step log records no step (it exists, empty, once personas ran). Otherwise the
        reason a run can't be ruled out."""
        try:
            rec = self.generation_record(dep)
        except Stop as e:
            return f"generation record unreadable: {e}"
        if rec is None or not gen or rec.get("generation") != gen:
            return "no generation record for this deployment generation"
        actions = {a.get("action") for a in rec.get("actions", []) if isinstance(a, dict)}
        if "run" in actions:
            return "its generation record shows a run started"
        t = self.steps_table()
        try:
            exists = self.tables.exists(t)
            if exists and self.tables.props(t).get(KIND_PROP) != "steps":
                return f"{t} is not the runner's step log"
            rows = self.tables.rows(t) if exists else []
        except Exception as e:  # noqa: BLE001
            return f"the step log {t} is unreadable ({first_line(e, 120)})"
        if rows:
            return f"the step log {t} records {len(rows)} step(s)"
        if not exists and actions:
            return f"the step log {t} is missing although {', '.join(sorted(actions))} ran"
        if exists and not actions:
            return f"the step log {t} exists but the generation record records no action that created it"
        return None

    def _notebook_result(self, r) -> dict:
        try:
            run = r.get("run") or self.w.jobs.get_run(r["run_id"])
            out = self.w.jobs.get_run_output(run.tasks[0].run_id).notebook_output
            return {"state": r["state"], "result": json.loads(out.result) if out and out.result else None, "url": r["url"]}
        except Exception as e:  # noqa: BLE001
            return {"state": r["state"], "url": r["url"], "note": first_line(e, 120)}

    def _identity_kind(self, rec) -> str:
        return {"service_principal": "ServicePrincipals", "group": "Groups"}.get(rec["kind"], "")

    def _receipt_decision(self, rec) -> tuple:
        if rec["kind"] == "acl":
            otype, oid, _ = rec["role"].split("|")
            try:
                levels = self.principal_levels(otype, oid, *acl_principal(rec))
                if levels is not None and not levels:
                    # no direct entry for that principal at all (e.g. its lab group was deleted, which drops the
                    # entry): nothing is left to remove, whoever the name now belongs to
                    return acl_teardown_action(rec, levels)
                why = self.acl_owner_check(rec)          # before anything is read as "the lab's entry"
                if why:
                    if self._group_entry_gone_with_group(rec, otype, oid):
                        return "gone", "group deleted (structured 404 by ID) and no direct entry under its name"
                    return "unresolved", f"{why}: manual review"
                return acl_teardown_action(rec, levels)
            except Exception as e:  # noqa: BLE001
                return "unresolved", f"couldn't read the ACL: {first_line(e, 120)}"
        return identity_teardown_action(rec, self.account_get(self._identity_kind(rec), rec["scim_id"]))

    def teardown_identities(self, st: IdentityStore | None, cp: dict, pending: list | None = None) -> list:
        """ACL entries first, then identities, from the receipts. Only exact matches are removed (verified).
        Every receipt not yet verified gone is processed, including ones an earlier attempt left unresolved or
        pending. `pending` collects service principals whose account deletion was refused for lack of permission
        (a workspace admin can't delete account service principals in every account): their workspace assignment is
        removed instead (verified) and they wait, recorded, for an account admin; they don't block the rest."""
        receipts = st.receipts() if st else cp.get("receipts", [])
        if st is not None and getattr(st, "untrusted", False):
            # Others can write the store: a receipt there proves nothing, so nothing is deleted from it. An empty
            # store (nothing was ever created) leaves nothing to do; anything else is manual review.
            return [f"{r['kind']} {r['display_name']}: receipt in an identity store others can write; not deleted, "
                    "check and remove by hand" for r in receipts if r["state"] in OPEN_RECEIPT_STATES]
        order = sorted((r for r in receipts if r["state"] in OPEN_RECEIPT_STATES), key=lambda r: r["kind"] != "acl")
        unresolved = []
        pending = pending if pending is not None else []

        def mark(rec, state, note):
            rec["state"], rec["note"] = state, note
            for c in cp.get("receipts", []):
                if (c["kind"], c["role"], c["scim_id"]) == (rec["kind"], rec["role"], rec["scim_id"]):
                    c["state"], c["note"] = state, note
            if st:
                st.set_receipt_state(rec, state, note)
        for rec in order:
            label = f"{rec['kind']} {rec['display_name']}"
            act, why = self._receipt_decision(rec)
            if act == "gone":
                mark(rec, "deleted", why); self.log(f"already gone: {label} ({why})")
            elif act == "remove":
                ok, why2 = self._remove_acl_entry(rec)
                if ok:
                    mark(rec, "deleted", why2); self.log(f"removed {acl_level(rec)} entry (verified): {label}")
                else:
                    mark(rec, "unresolved", why2); unresolved.append(f"{label}: {why2}")
            elif act == "delete":
                kind = self._identity_kind(rec)
                try:
                    self.api("DELETE", f"{ACCOUNT_SCIM}/{kind}/{rec['scim_id']}")
                except Exception as e:  # noqa: BLE001
                    if not is_not_found(e):
                        if kind == "ServicePrincipals" and is_denied(e):
                            note = self._unassign_service_principal(rec)
                            if note.startswith("unassigned"):
                                mark(rec, "pending_account_admin", f"{note}; account deletion refused "
                                     f"({first_line(e, 100)}): an account admin must delete it")
                                pending.append(f"{label} (account ID {rec['scim_id']}, application ID "
                                               f"{rec['application_id']})")
                                self.log(f"PENDING {label}: {note}; an account admin must delete the account service "
                                         "principal")
                                continue
                            mark(rec, "unresolved", f"delete refused and {note}")
                            unresolved.append(f"{label}: delete refused, {note}"); continue
                        mark(rec, "unresolved", f"delete failed: {first_line(e, 150)}")
                        unresolved.append(f"{label}: delete failed"); continue
                after = retry(lambda: self.account_get(kind, rec["scim_id"]), tries=12, sleep=self.sleep,
                              ok=lambda v: v is None)
                if after is None:
                    mark(rec, "deleted", "deleted; structured 404 verified"); self.log(f"deleted (verified 404): {label}")
                else:
                    mark(rec, "unresolved", "still present (or unreadable) after DELETE")
                    unresolved.append(f"{label}: not verified gone")
            else:
                mark(rec, "unresolved", why); self.log(f"UNRESOLVED {label}: {why}")
                unresolved.append(f"{label}: {why}")
        return unresolved

    def _unassign_service_principal(self, rec) -> str:
        """Remove the workspace assignment of a receipted service principal (workspace SCIM delete), only after the
        live workspace identity matches the receipt (ID, displayName, applicationId); verified by a stable not-found.
        -> 'unassigned …' on success, else why not."""
        sid = str(rec.get("scim_id") or "")
        try:
            live = self.w.service_principals.get(sid)
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return "unassigned (no longer in this workspace)"
            return f"couldn't read its workspace identity ({first_line(e, 100)})"
        if live.display_name != rec.get("display_name") or live.application_id != rec.get("application_id"):
            return "its workspace identity no longer matches the receipt: manual review"
        try:
            self.w.service_principals.delete(sid)
        except Exception as e:  # noqa: BLE001
            if not is_not_found(e):
                return f"couldn't remove its workspace assignment ({first_line(e, 100)})"
        # Workspace SCIM is eventually consistent and flaps for a while after the delete (seen live: found / not found
        # alternating for minutes). Verified only by three not-founds in a row; if it shows up again, the (idempotent)
        # delete is repeated. Bounded: about five minutes.
        gone = 0
        for _ in range(60):
            if self._absent(lambda: self.w.service_principals.get(sid)):
                gone += 1
                if gone >= 3:
                    return "unassigned from this workspace (verified)"
            else:
                gone = 0
                try:
                    self.w.service_principals.delete(sid)
                except Exception as e:  # noqa: BLE001
                    if not is_not_found(e):
                        return f"couldn't remove its workspace assignment ({first_line(e, 100)})"
            self.sleep(5)
        return "its workspace assignment didn't verifiably go away"

    def _group_by_id(self, gid: str):
        """(id, displayName) of the live workspace group, None after a structured not-found, else {'error': ...}."""
        try:
            g = self.w.groups.get(str(gid))
            return str(g.id), g.display_name
        except Exception as e:  # noqa: BLE001
            return None if is_not_found(e) else {"error": first_line(e, 120)}

    def _group_entry_gone_with_group(self, rec, otype, oid) -> bool:
        """A group's ACL entries go with the group. True only if the recorded group ID is a structured not-found AND
        nobody holds a direct entry under its name now (a new group with that name and an entry: manual review)."""
        ptype, who = acl_principal(rec)
        gid = _proof(rec).get("principal_id") or rec.get("scim_id")
        if ptype != "group" or not gid or not receipt_proof_ok(rec) or self._group_by_id(gid) is not None:
            return False
        levels = self.principal_levels(otype, oid, ptype, who)
        return levels is None or not levels

    def acl_owner_check(self, rec) -> str | None:
        """Group ACL receipts: None only if the group the ACL entry names is still exactly the group recorded at grant
        time (same ID, same name, the only group with that name). Service principal receipts key on the immutable
        application ID, so they need no lookup."""
        ptype, who = acl_principal(rec)
        if ptype != "group":
            return None
        gid = _proof(rec).get("principal_id") or rec.get("scim_id")
        try:
            named = groups_named(self.w, who)
        except Exception as e:  # noqa: BLE001
            return f"couldn't look up group {who}: {first_line(e, 120)}"
        return group_identity_verdict(gid, who, named, self._group_by_id(gid) if gid else None)

    def _remove_acl_entry(self, rec) -> tuple:
        """Remove exactly the recorded entry (PUT of every other direct entry, unchanged), then verify the principal
        has no direct entry and every other direct entry is still there."""
        from databricks.sdk.service.iam import AccessControlRequest
        otype, oid, _ = rec["role"].split("|")
        if otype == "jobs":
            self.own_job(oid)
        ptype, who = acl_principal(rec)
        why = self.acl_owner_check(rec)                  # re-checked right before the ACL is changed
        if why:
            return False, f"{why}: manual review"
        field_ = PRINCIPAL_FIELD[ptype]
        want = acl_level(rec)
        acl = self.w.permissions.get(otype, oid).access_control_list or []
        mine = sorted(direct_levels(acl, ptype, who))
        if mine != [want]:
            return False, f"live entry changed to {mine} before removal"

        def entries(acl_):
            return [(a, p) for a in acl_ for p in (a.all_permissions or [])
                    if not p.inherited and getattr(a, field_, None) != who]

        def key(a, p):      # "" for the absent names: an ACL mixes user, group and service principal entries
            return (a.user_name or "", a.group_name or "", a.service_principal_name or "",
                    str(getattr(p.permission_level, "value", p.permission_level) or ""))
        keep = entries(acl)
        others = sorted(key(a, p) for a, p in keep)
        try:
            self.w.permissions.set(otype, oid, access_control_list=[
                AccessControlRequest(user_name=a.user_name, group_name=a.group_name,
                                     service_principal_name=a.service_principal_name, permission_level=p.permission_level)
                for a, p in keep])
        except Exception as e:  # noqa: BLE001 - refused: unresolved, never claimed removed, the ACL is unchanged
            if "no existing owner must provide a new owner" in str(e):
                # Seen live on a Serverless Starter Warehouse (no IS_OWNER entry). The lab never assigns an owner;
                # the entry stays reported until its group returns 404 and no direct entry remains.
                return False, (f"ACL change refused: {otype} {oid} has no existing owner, so its ACL can't be rewritten "
                               "without assigning one (the lab never does); the entry is reported until its group "
                               "returns 404 by ID and no direct entry remains: run uninstall again to re-check")
            return False, (f"ACL change refused ({first_line(e, 150)}); the entry is reported until its group returns "
                           "404 by ID and no direct entry remains: run uninstall again to re-check")
        acl2 = self.w.permissions.get(otype, oid).access_control_list or []
        left = direct_levels(acl2, ptype, who)
        if left:
            return False, f"entry still present after removal: {left}"
        if sorted(key(a, p) for a, p in entries(acl2)) != others:
            return False, "other direct entries changed during the removal: manual review"
        return True, f"exact {want} entry removed; other entries unchanged (verified)"

    def schema_inventory(self, full: str) -> dict:
        """Everything still inside a schema: tables/views, functions, volumes, models, AI services, connections."""
        c, s = full.split(".")
        inv = {"table": [t.name for t in self.w.tables.list(catalog_name=c, schema_name=s)],
               "function": [f.name for f in self.w.functions.list(catalog_name=c, schema_name=s)],
               "volume": [v.name for v in self.w.volumes.list(catalog_name=c, schema_name=s)],
               "registered_model": [m.name for m in self.w.registered_models.list(catalog_name=c, schema_name=s)]}
        for kind in ("model-services", "mcp-services", "model-provider-services"):
            r = self.api("GET", f"{UC}/{kind}", query={"parent": f"schemas/{full}"}) or {}
            inv[kind.rstrip("s")] = [x.get("full_name") or x.get("name") for x in r.get(kind.replace("-", "_"), []) or []]
        inv["connection"] = [x.full_name for x in self.w.connections.list()
                             if (x.full_name or "").startswith(full + ".")]
        return {k: v for k, v in inv.items() if v}

    def _absent(self, get) -> bool:
        """True only if get() fails with a STRUCTURED not-found."""
        try:
            get()
            return False
        except Exception as e:  # noqa: BLE001
            return is_not_found(e)

    def _delete(self, delete, get, what):
        """Call delete(); if it errors, the object counts as already gone only if a GET proves it (structured 404).
        Deleting an already-deleted job, for example, fails with INVALID_PARAMETER_VALUE, which proves nothing."""
        try:
            delete()
        except Exception as e:  # noqa: BLE001
            if not (is_not_found(e) or self._absent(get)):
                raise Stop(f"couldn't delete {what}: {first_line(e, 150)}")

    def _gone(self, fn, what):
        def check():
            try:
                fn()
                return False
            except Exception as e:  # noqa: BLE001
                if is_not_found(e):
                    return True
                raise
        if not retry(check, tries=12, sleep=self.sleep, ok=lambda v: v):
            raise Stop(f"{what} still exists after delete (or isn't verifiably gone)")

    DESTROYERS = ("model_service", "dashboard", "sql_warehouse", "runner_dashboard", "runner_tables", "schema", "job", "bundle_folder")

    def _destroy(self, kind, rid, cp: dict, st: IdentityStore | None):
        """One bundle resource of the uninstall: each kind has its own guarded method that proves ownership (sealed
        inventory, own_job, folder inventory) before its first change (test_nb_every_change_is_guarded)."""
        if kind not in self.DESTROYERS:
            raise Unproven(f"refusing to remove {kind} {rid}: not a resource kind this lab removes")
        return getattr(self, f"_destroy_{kind}")(rid, cp, st)

    def _destroy_model_service(self, rid, cp: dict, st: IdentityStore | None):
        """The lab's model service (sealed inventory)."""
        cfg = self.cfg
        # proof first: the service must be the SEALED inventory's lab_chat (a tampered bundle state can name
        # any service in the lab schema); only then is its inference table queued for the runner_tables step
        self.require_sealed("model_services", rid, cp)
        [name(x) for x in rid.split(".")]
        try:
            svc = self.api("GET", f"{UC}/model-services/{rid}")
        except Exception as e:  # noqa: BLE001
            if not is_not_found(e):
                raise
            return
        # its inference table, while the service still exists: with a recorded table ID, _destroy_runner_tables drops
        # it (preferred proof); without one, only the live ownership proof (_inference_table_decision with the
        # service) drops it here, right after the check. Not proven: kept, left for manual review by runner_tables.
        if dep_mode_demo(cp) and not (cp.get("inference_table") or {}).get("table_id"):
            try:
                decision = self._inference_table_decision(cp, service=rid)
            except Stop as e:
                decision = None
                self.log(f"NOTE: {e}")
            self.save_checkpoint(cp, self.bound_dep())  # the proof path (or why not) first, then the drop
            try:
                self._drop_inference_table(cp, decision)     # rechecks the decided table ID and owner first
            except Stop as e:                             # kept: runner_tables leaves it for manual review
                self.log(f"NOTE: {e}")
                self.save_checkpoint(cp, self.bound_dep())
        self._delete(lambda: self.api("DELETE", f"{UC}/model-services/{rid}"),
                     lambda: self.api("GET", f"{UC}/model-services/{rid}"), f"model service {rid}")
        self._gone(lambda: self.api("GET", f"{UC}/model-services/{rid}"), f"model service {rid}")

    def _destroy_dashboard(self, rid, cp: dict, st: IdentityStore | None):
        """The bundle's results dashboard: sealed inventory AND still inside the deployment folder."""
        cfg = self.cfg
        self.require_sealed("dashboards", rid, cp)       # sealed inventory, then the folder check below
        # The bundle's dashboard: trashed only if the bundle state (bundle_resources) AND the sealed inventory
        # record its ID and it still lives in the deployment folder; anything else is never trashed.
        try:
            live = self.w.lakeview.get(rid)
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return
            raise Stop(f"couldn't read dashboard {rid}: {first_line(e, 150)}")
        if str(_v(getattr(live, "lifecycle_state", "")) or "") == "TRASHED":
            return
        sealed = cp.get("folder_inventory") or cp.get("bundle_inventory")
        why = bundle_dashboard_check(rid, sealed, (cp.get("deployment") or {}).get("root"), live)
        if why:
            raise Stop(f"dashboard {rid} is not trashed ({why}): manual review, then uninstall again")
        try:
            self.w.lakeview.trash(rid)
        except Exception as e:  # noqa: BLE001
            if is_not_found(e) or self._absent(lambda: self.w.lakeview.get(rid)):
                return
            if str(_v(getattr(self.w.lakeview.get(rid), "lifecycle_state", "")) or "") != "TRASHED":
                raise Stop(f"couldn't trash dashboard {rid}: {first_line(e, 150)}")
        if str(_v(getattr(self.w.lakeview.get(rid), "lifecycle_state", "")) or "") != "TRASHED":
            raise Stop(f"dashboard {rid} isn't TRASHED after trash")

    def _destroy_sql_warehouse(self, rid, cp: dict, st: IdentityStore | None):
        """The lab's own warehouse (choice B): sealed inventory AND the lab's name and tag."""
        cfg = self.cfg
        self.require_sealed("sql_warehouses", rid, cp)   # sealed inventory, then name and tag below
        # The lab's own warehouse (choice B): deleted only if the bundle state (bundle_resources) AND the sealed
        # inventory record its ID and it still has the lab's name and tag. An existing warehouse is never in the
        # bundle state, so it is never listed here.
        try:
            live = self.w.warehouses.get(rid)
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return
            raise Stop(f"couldn't read SQL warehouse {rid}: {first_line(e, 150)}")
        if str(_v(getattr(live, "state", "")) or "") in ("DELETED", "DELETING"):
            return
        sealed = cp.get("folder_inventory") or cp.get("bundle_inventory") or {}
        why = lab_warehouse_delete_check(rid, sealed, cfg.prefix, (cp.get("deployment") or {}).get("target")
                                         or cfg.target, live)
        if why:
            raise Stop(f"SQL warehouse {rid} is not deleted ({why}): manual review, then uninstall again")
        self._delete(lambda: self.w.warehouses.delete(rid), lambda: self.w.warehouses.get(rid),
                     f"SQL warehouse {rid}")
        gone = retry(lambda: self._warehouse_gone(rid), tries=12, ok=bool, sleep=self.sleep)
        if not gone:
            raise Stop(f"SQL warehouse {rid} still exists after delete: uninstall again to resume")

    def _destroy_runner_dashboard(self, rid, cp: dict, st: IdentityStore | None):
        """A dashboard an earlier runner version created: never trashed, listed for manual review."""
        cfg = self.cfg
        # Only in a checkpoint written by an earlier version (the runner no longer creates dashboards): never
        # trashed by this version. Listed for manual review; the folder step keeps the folder while it is there.
        self.log(f"[manual] dashboard {rid} was created by an earlier version of the runner: not trashed; trash "
                 "it by hand if it is yours")

    def _destroy_runner_tables(self, rid, cp: dict, st: IdentityStore | None):
        """The runner's own tables in the sealed lab schema: step log (marker), identity store (creation record), the
        model service's inference table (recorded absent before the first run and its ID when it appeared)."""
        cfg = self.cfg
        self.require_sealed("schemas", rid, cp)          # the runner's tables live only in the sealed lab schema
        # every decision before the first drop: a table kept for manual review stops this step with nothing dropped
        inference = None
        if dep_mode_demo(cp):
            try:
                inference = self._inference_table_decision(cp)
            except Stop as e:                         # never dropped: left for manual review, listed at the end
                self.leave_for_manual_review(cp, "tables", "inference_table", self.inference_table_full(), str(e))
        if self.tables.exists(self.steps_table()):
            if self.tables.props(self.steps_table()).get(KIND_PROP) != "steps":
                raise Stop(f"{self.steps_table()} has no runner marker: not dropped (manual review)")
            self.tables.drop(self.steps_table())
        if st:
            st.drop()
            # recorded in the sealed checkpoint at once: if a later part of this step fails, the resume uses the
            # checkpoint's receipts instead of stopping on a store whose tables are (now, by us) gone
            cp["identity_store_dropped"] = {"tables": sorted(st.full.values()), "at": str(now())}
            self.save_checkpoint(cp, self.bound_dep())
        if inference:
            try:
                self._drop_inference_table(cp, inference)    # rechecks the decided table ID first
            except Stop as e:                             # never dropped: left for manual review, listed at the end
                self.leave_for_manual_review(cp, "tables", "inference_table", self.inference_table_full(), str(e))

    def live_presence(self, kind: str, rid: str) -> str:
        """'gone' (structured not-found), 'present', or 'unknown' (unreadable, or a kind this can't read) for an
        entry left for manual review. Only 'gone' ever resolves an entry."""
        get = {"tables": lambda: self.w.tables.get(rid), "schemas": lambda: self.w.schemas.get(rid),
               "jobs": lambda: self.w.jobs.get(int(rid)),
               "model_services": lambda: self.api("GET", f"{UC}/model-services/{rid}"),
               "dashboards": lambda: self.w.lakeview.get(rid),
               "sql_warehouses": lambda: self.w.warehouses.get(rid)}.get(kind)
        if get is None:
            return "unknown"
        try:
            live = get()
        except Exception as e:  # noqa: BLE001
            return "gone" if is_not_found(e) else "unknown"
        if kind == "dashboards" and str(_v(getattr(live, "lifecycle_state", "")) or "") == "TRASHED":
            return "gone"
        return "present"

    def resolve_manual_review(self, cp: dict, kind: str, rid: str, how: str):
        """Remove the entry (kind, rid) from what is left for manual review, recording how it was resolved."""
        left = cp.get("left_for_manual_review") or []
        keep = [x for x in left if not (x[0] == kind and str(x[2]) == str(rid))]
        if len(keep) == len(left):
            return
        cp["left_for_manual_review"] = keep
        (cp.get("left_reasons") or {}).pop(str(rid), None)
        cp.setdefault("manual_review_resolved", []).append({"kind": kind, "id": str(rid), "how": how,
                                                            "at": str(now())})
        self.log(f"manual review resolved: {kind} {rid} ({how})")

    def recheck_manual_review(self, cp: dict) -> bool:
        """On resume: re-check every entry left for manual review against the live workspace. A structured not-found
        resolves it (cleared, recorded in the checkpoint); still present or unreadable keeps it. True if any was
        resolved. An entry is never cleared without this live check (or the verified drop in _destroy_schema)."""
        resolved = False
        for kind, _, rid in [tuple(x) for x in cp.get("left_for_manual_review") or []]:
            state = self.live_presence(kind, str(rid))
            if state == "gone":
                self.resolve_manual_review(cp, kind, rid, "live re-check on resume: structured not-found")
                resolved = True
            else:
                self.log(f"still left for manual review: {kind} {rid} ({state})")
        return resolved

    def leave_for_manual_review(self, cp: dict, kind: str, key: str, rid: str, why: str):
        """Record in the checkpoint that `rid` is left for manual review (never changed), with the reason; the
        deployment folder is then kept, and uninstall ends listing it."""
        left = cp.setdefault("left_for_manual_review", [])
        if [kind, key, str(rid)] not in [list(x) for x in left]:
            left.append([kind, key, str(rid)])
        cp.setdefault("left_reasons", {})[str(rid)] = first_line(why, 300)
        self.log(f"left for manual review: {kind} {rid} ({first_line(why, 200)})")

    def _inference_table_decision(self, cp: dict, service: str | None = None) -> str | None:
        """'drop' if the model service's inference table may be dropped, None if it is already gone; anything else:
        kept, manual review (Stop; uninstall resumes once resolved). Two proofs, recorded in cp["inference_table_proof"]:
        - recorded_id (preferred, used whenever a table ID was recorded): the generation recorded it absent before the
          first run and its UC table ID when it appeared, and the live table still has exactly that ID;
        - ownership (only with no recorded ID, and only from the model service step: service = the sealed service ID,
          which must still exist): inference_ownership_decision on the live service and table, read right now."""
        full = self.inference_table_full()
        proof = cp.get("inference_table") or {}
        if proof.get("table_id") or not service:
            ok = proof.get("absent_before") is True and bool(proof.get("table_id")) and proof.get("table") == full
            action, why = sealed_table_drop_decision(full, proof.get("table_id") if ok else None, self.w)
            if action == "gone":
                return None
            if action != "drop" or not ok:
                earlier = (cp.get("inference_table_proof") or {}).get("kept")
                raise Stop(f"inference table {full} is kept for manual review ("
                           + (why if ok else "no table ID recorded when it appeared, or it existed before the first run")
                           + (f"; ownership not proven: {earlier}" if earlier else "")
                           + "): drop it by hand if it is the lab's, then uninstall again")
            cp["inference_table_proof"] = {"path": "recorded_id", "proof": why, "table_id": str(proof["table_id"]),
                                           "at": str(now())}
            return "drop"
        try:
            self.require_sealed("schemas", self.cfg.full_schema, cp)
            info = self.w.tables.get(full)
            svc = self.api("GET", f"{UC}/model-services/{service}")
        except Exception as e:  # noqa: BLE001 - unreadable: never dropped (a structured not-found of the table: gone)
            if self._absent(lambda: self.w.tables.get(full)):
                return None
            action, why = "manual", f"unreadable ({first_line(e, 150)})"
        else:
            origin = cp.get("generation_origin") or {}
            action, why = inference_ownership_decision(full, service, self.cfg.full_schema, origin.get("by"), svc,
                                                       info, origin.get("at"))
        if action != "drop":
            cp["inference_table_proof"] = {"path": None, "kept": first_line(why, 300), "at": str(now())}
            raise Stop(f"inference table {full} is kept for manual review (no table ID recorded; ownership not "
                       f"proven: {why}): drop it by hand if it is the lab's, then uninstall again")
        cp["inference_table_proof"] = {"path": "ownership", "proof": why, "table_id": str(info.table_id),
                                       "owner": str(info.owner), "at": str(now())}
        return "drop"

    def _drop_inference_table(self, cp: dict, decision: str | None = "check"):
        """Drop the inference table after _inference_table_decision (decision 'check': decide now, recorded ID only).
        DROP TABLE, never CASCADE."""
        full = self.inference_table_full()
        if decision == "check":
            decision = self._inference_table_decision(cp)
        if decision != "drop":
            return
        # immediately before the DROP: the live table must still be the decided one (same UC table ID, same owner,
        # in the sealed schema); replaced, changed or unreadable: not dropped, manual review
        proof = cp.get("inference_table_proof") or {}
        try:
            why = inference_drop_recheck(full, self.cfg.full_schema, proof, self.w.tables.get(full))
        except Exception as e:  # noqa: BLE001 - only a structured not-found proves it is gone
            if is_not_found(e):
                return
            why = f"unreadable right before the drop ({first_line(e, 150)})"
        if why:
            cp["inference_table_proof"] = {"path": None, "kept": first_line(why, 300), "decided": proof,
                                           "at": str(now())}
            raise Stop(f"inference table {full} is kept for manual review ({why}): drop it by hand if it is the "
                       "lab's, then uninstall again")
        self.tables.drop(full)
        self._gone(lambda: self.w.tables.get(full), f"table {full}")
        self.log(f"inference table {full} dropped ({(cp.get('inference_table_proof') or {}).get('path')} proof)")

    def _destroy_schema(self, rid, cp: dict, st: IdentityStore | None):
        """A sealed lab schema, only when empty (never CASCADE)."""
        cfg = self.cfg
        if rid not in (cfg.full_schema, cfg.tools_schema):
            raise Stop(f"refusing to drop {rid}: not this lab's schema")
        self.require_sealed("schemas", rid, cp)
        try:
            left = schema_leftovers(self.schema_inventory(rid))
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return
            raise Stop(f"couldn't list the contents of {rid} ({first_line(e, 150)}): not dropped")
        kept = {f"table {str(v).rsplit('.', 1)[-1]}" for k, _, v in (cp.get("left_for_manual_review") or [])
                if k == "tables" and str(v).startswith(rid + ".")}
        if left and kept and set(left) <= kept:
            # only what this uninstall left for manual review is still in it: the schema is left too, never dropped
            self.leave_for_manual_review(cp, "schemas", "lab", rid, "holds " + ", ".join(sorted(left)))
            return LEFT
        if left:
            raise Stop(f"schema {rid} is not empty after the scoped cleanup; not dropped. Review and remove by "
                       "hand, then uninstall again:\n  " + "\n  ".join(left[:50]))
        [name(x) for x in rid.split(".")]
        # Unity Catalog API, never force (like DROP SCHEMA without CASCADE: refused if not empty; it is empty, verified
        # above). No SQL warehouse needed: a resumed uninstall may run after the lab's own warehouse is gone.
        self.w.schemas.delete(rid)
        self._gone(lambda: self.w.schemas.get(rid), f"schema {rid}")
        # left for manual review earlier (it held a kept table, since resolved): this verified drop resolves it
        self.resolve_manual_review(cp, "schemas", rid, "dropped by this uninstall once empty (verified gone)")

    def _destroy_job(self, rid, cp: dict, st: IdentityStore | None):
        """A job of the sealed inventory, bundle-deployed from the bound root (own_job / job_write)."""
        cfg = self.cfg
        if self.own_job(rid, missing_ok=True) is None:
            return
        self._delete(lambda: self.job_write("delete", rid), lambda: self.w.jobs.get(int(rid)), f"job {rid}")
        self._gone(lambda: self.w.jobs.get(int(rid)), f"job {rid}")

    def _destroy_bundle_folder(self, rid, cp: dict, st: IdentityStore | None):
        """The bound deployment root, object by object, only what the sealed folder inventory proves."""
        cfg = self.cfg
        if cp.get("left_for_manual_review"):
            self.log(f"deployment folder {rid} kept: its bundle state and records list what is left for manual review")
            return LEFT
        if not same_root(rid, self.bound_root()):
            raise Stop(f"refusing to delete {rid}: not the deployment root this run is bound to "
                       f"({self.bound_root()})")
        root = ws_path(rid)
        home = f"/Users/{self.me.user_name}"
        if root.rstrip("/") in ("", "/Users", home) or len(root.strip("/").split("/")) < 3 or "/.bundle/" not in root:
            raise Stop(f"refusing to delete {rid}: not a bundle root")
        try:
            info = self.w.workspace.get_status(root)
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return
            raise
        if getattr(info.object_type, "value", str(info.object_type)) != "DIRECTORY":
            raise Stop(f"refusing to delete {rid}: it is a {info.object_type}, not the bundle's own folder")
        # Never a recursive delete, and only the SEALED inventory proves ownership: every object must be in it;
        # each is deleted on its own (the bundle's and runner's record files last), then the folders bottom-up.
        fi = self.folder_inventory(rid, cp)
        dashboards = {str(v): None for v in (fi.get("dashboards") or {}).values()}
        objs = self._walk(root)
        delete, manual = folder_decisions(objs, root, fi["objects"], dashboards, fi["dirs"])
        if manual:
            raise Stop(f"the deployment folder {rid} holds content the lab can't prove it created; nothing in it "
                       "was deleted and it is kept (manual review). Remove or move these by hand, then run "
                       "uninstall again:\n  " + "\n  ".join(manual[:50]))
        for path, otype in delete:
            try:
                self.w.workspace.delete(path)
            except Exception as e:  # noqa: BLE001
                if not (is_not_found(e) or self._absent(lambda p=path: self.w.workspace.get_status(p))):
                    raise Stop(f"couldn't delete {path} ({first_line(e, 150)}): uninstall again to resume")
        self._gone(lambda: self.w.workspace.get_status(root), f"folder {rid}")


    def _warehouse_gone(self, rid: str) -> bool:
        """True after a structured not-found, or once the warehouse reads back as DELETED."""
        try:
            return str(_v(getattr(self.w.warehouses.get(rid), "state", "")) or "") == "DELETED"
        except Exception as e:  # noqa: BLE001
            if is_not_found(e):
                return True
            raise

    def folder_inventory(self, rid: str, cp: dict) -> dict:
        """The inventory the folder cleanup may use. First time: the generation's SEALED inventory (copied into the
        checkpoint when uninstall started), only if the live deployment record still matches it exactly; it is then
        persisted in the checkpoint BEFORE anything is deleted. On resume: that checkpoint copy (sealed checkpoint),
        checked against the generation record while it still exists and against the live deployment record if it is
        still there; never re-derived from a possibly half-deleted folder."""
        dep = Deployment(**cp["deployment"])
        fi = cp.get("folder_inventory")
        if fi:
            if inventory_sha(fi) != fi.get("sha256"):
                raise Stop("the folder inventory in the uninstall checkpoint doesn't match its checksum: manual review")
            rec = None
            try:
                rec = self.generation_record(dep)
            except Stop:
                rec = None
            if rec and rec.get("generation") == cp.get("generation") and \
                    (rec.get("bundle_inventory") or {}).get("sha256") != fi["sha256"]:
                raise Stop("the generation record's sealed inventory changed during uninstall: manual review")
            live = self.live_inventory(rid)
            if live is not None and inventory_change(fi, live)[0] not in ("ok", "seq_only"):
                raise Stop("the bundle's deployment record changed during uninstall "
                           f"({inventory_change(fi, live)[1]}): manual review, nothing more deleted")
            return fi
        sealed = cp.get("bundle_inventory")
        live = self.live_inventory(rid)
        state, detail = inventory_change(sealed, live)
        if state not in ("ok", "seq_only"):                # seq only: identical content, the sealed inventory holds
            every = "".join(f"\n  {c} {p_} ({a_ or '-'} -> {b_ or '-'})" for c, p_, a_, b_ in
                            inventory_delta(sealed, live)) if live and sealed else ""
            raise Stop(f"bundle inventory: {detail}. The deployment folder {rid} is kept and nothing in it was deleted "
                       f"(manual review; a redeploy is re-sealed by ./lab install or a confirmed run){every}")
        cp["folder_inventory"] = {**sealed, "verified_against": "sealed generation record and live deployment record",
                                  "at": str(now())}
        self.save_checkpoint(cp, dep)               # persisted (home folder too) before the first deletion
        return cp["folder_inventory"]


def _fuse(path: str, root: str = "/Workspace") -> str:
    return path if path.startswith(root) else root + path


def _read_text_fuse(path: str, root: str = "/Workspace") -> str:
    p = _fuse(path, root)
    with open(p, newline="") as f:          # keep line endings exactly (the export checksum covers them)
        return f.read()


def _write_text_fuse(path: str, text: str, root: str = "/Workspace"):
    p = _fuse(path, root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", newline="") as f:     # no newline translation: the bytes written are the bytes hashed
        f.write(text)
