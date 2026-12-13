"""The cells of the Git-folder notebooks (RUN, UNINSTALL, EVIDENCE), on top of the same runner as ./lab (runner.py).

No notebook has a target, catalog, prefix, warehouse, action or confirm setting:
* detect()  reads them from this bundle's deployment(s) by the current user (runner.detect_deployments: the bundle
            state and the deployed audit job under /Workspace/Users/<me>/.bundle/genai-governance-lab/<target>) and
            cross-checks them against the Git folder's databricks.yml. None deployed: STOP (Deploy first). Both
            targets deployed: the one widget `target` (default none) and STOP until a target is chosen. The lab
            target's account ID is inferred (client configuration, an earlier run's identity store record,
            system.access.workspaces_latest); only if that fails is there an `account_id` widget.
* RUN       detect -> preflight -> run -> results. `run` acts only on the preflight report the preflight cell of
            this notebook session showed (no STOP rows, single use, re-checked unchanged; a re-seal is bound to its
            checksum), so Run all does the normal thing and nothing else.
* UNINSTALL detect -> plan -> uninstall: the uninstall cell removes only while the notebook's `confirm` widget
            (created by its first cell, default false) is true, and only what the plan cell showed in this session;
            otherwise it prints the plan again and removes nothing. After a successful uninstall it removes the
            widget and the next cell re-creates it at false (a widget can't be re-created in the cell that removed
            it, and dbutils.widgets has no setter).
* EVIDENCE  (lab target, the next day) detect -> check -> evidence.
"""
from __future__ import annotations

import json
import os

from checks import first_line, is_not_found
from runner import (NO_CHOICE, TARGETS, Ambiguous, NoDeployment, NotConfirmed, Runner, Stop, choose_deployment,  # noqa: F401
                    detect_deployments, git_folder_mismatches, git_folder_settings, infer_account_id,
                    parse_config)

PURPOSES = {"run": "run", "run_audit": "run", "uninstall": "uninstall", "evidence": "evidence"}   # -> runner action
# The run mode each notebook runs: RUN the install's own (lab install: LAB, audit install: AUDIT), RUN_AUDIT always
# AUDIT (lab install only), so Run all never picks the wrong mode.
RUN_MODE_OF = {"run": "", "run_audit": "AUDIT", "uninstall": "", "evidence": ""}
# The only widgets a notebook may create: `target` only when both targets are deployed, `account_id` only for the lab
# target when the account ID can't be inferred, the two optional manual_* settings only for the lab target.
TARGET_WIDGET, ACCOUNT_WIDGET, MANUAL_WIDGETS = "target", "account_id", ("manual_app_ids", "manual_groups")
# The UNINSTALL notebook's one confirmation: a dropdown, default false. Its first cell creates it with exactly these
# values (it runs before this module can be imported); confirm_widget re-creates it after a successful uninstall.
CONFIRM_WIDGET, CONFIRM_CHOICES, CONFIRM_LABEL = "confirm", ("false", "true"), \
    "confirm: true = remove what the plan cell shows"
ACCOUNT_HELP = "the Account console: your profile menu, top right, shows the account ID"
ACCOUNT_SQL = ("SELECT DISTINCT account_id FROM system.access.workspaces_latest "
               "WHERE CAST(workspace_id AS STRING) = :ws")


class StepStop(RuntimeError):
    """How a notebook cell stops: one clear message, no runner traceback."""


def _cell(fn):
    def wrapped(*a, **kw):
        try:
            return fn(*a, **kw)
        except Stop as e:            # NotConfirmed, NoDeployment, Ambiguous are Stops too
            raise StepStop(f"STOP: {e}") from None
    wrapped.__name__, wrapped.__doc__ = fn.__name__, fn.__doc__
    return wrapped


def read_optional(w, path: str) -> str | None:
    """A workspace file's text, None only for a structured not-found (Workspace API, not the FUSE mount)."""
    from databricks.sdk.service.workspace import ExportFormat
    try:
        with w.workspace.download(path, format=ExportFormat.AUTO) as f:
            return f.read().decode("utf-8")
    except Exception as e:  # noqa: BLE001
        if is_not_found(e):
            return None
        raise Stop(f"{path} not readable ({first_line(e, 150)}): the deployment can't be read")


def get_job(w, job_id):
    try:
        return w.jobs.get(int(job_id))
    except Exception as e:  # noqa: BLE001
        if is_not_found(e):
            return None
        raise Stop(f"job {job_id} not readable ({first_line(e, 150)})")


def _widget(dbutils, key: str, make) -> str:
    try:
        return dbutils.widgets.get(key)
    except Exception:  # noqa: BLE001 - not created yet in this session
        make()
        return dbutils.widgets.get(key)


def _table(display):
    def show(rows):
        try:
            import pandas as pd
            display(pd.DataFrame(rows))
        except ImportError:
            display(rows)
    return show


@_cell
def detect(dbutils, spark, display, root: str, purpose: str, w=None, log=print, runner_cls=Runner,
           read=None) -> Runner:
    """The detect cell: the deployment this Git folder made, printed, and a runner bound to exactly it.
    read(path) -> text | None: how workspace files are read (default: the Workspace API)."""
    if purpose not in PURPOSES:
        raise ValueError(purpose)
    if w is None:
        from databricks.sdk import WorkspaceClient
        w = WorkspaceClient()
    read = read or (lambda p: read_optional(w, p))
    me = w.current_user.me().user_name
    found = detect_deployments(me, read, lambda j: get_job(w, j))
    choice = ""
    if len(found) > 1:                      # the one case with a target widget: both targets are deployed
        choice = _widget(dbutils, TARGET_WIDGET, lambda: dbutils.widgets.dropdown(
            TARGET_WIDGET, NO_CHOICE, [NO_CHOICE, *TARGETS], "target (both are deployed: choose one)"))
    f = choose_deployment(found, choice, allow_partial=purpose == "uninstall")
    if purpose == "evidence" and f.target != "lab":
        raise Stop("the EVIDENCE notebook is for the lab target; the audit target has no evidence run")
    if purpose == "run_audit" and f.target != "lab":
        raise Stop("this is the audit install: every run of it is an AUDIT run. Use the RUN notebook (RUN_AUDIT is "
                   "for an AUDIT run on a lab install)")
    mism = git_folder_mismatches(f, git_folder_settings(root, f.target))
    if mism and purpose != "uninstall":
        raise Stop(f"this Git folder's databricks.yml doesn't match the {f.target} deployment at {f.root}:\n  - "
                   + "\n  - ".join(mism) + "\nRedeploy from this Git folder (Deploy, same target), or undo the edit "
                   "in databricks.yml, then run this notebook again.")
    acc, acc_from, manual = "", "", {}
    if f.target == "lab" and purpose != "run_audit":     # an AUDIT run needs no account ID (no personas)
        acc, acc_from = infer_account_id(
            getattr(w.config, "account_id", "") or "", read(f"{f.root}/runner/identity_store.json"),
            lambda: [r.asDict() for r in spark.sql(ACCOUNT_SQL, args={"ws": str(w.get_workspace_id())}).collect()])
        if not acc:
            acc = _widget(dbutils, ACCOUNT_WIDGET, lambda: dbutils.widgets.text(
                ACCOUNT_WIDGET, "", "account_id (lab target; see the detect cell)")).strip()
            if not acc:
                raise Stop(f"the account ID couldn't be inferred ({acc_from}). Enter it in the account_id widget at "
                           f"the top of this notebook ({ACCOUNT_HELP}), then run the notebook again.")
            acc_from = "the account_id widget"
        for k in MANUAL_WIDGETS:            # optional fallback for pre-provisioned personas (docs/workspace-setup.md)
            manual[k] = _widget(dbutils, k, lambda k=k: dbutils.widgets.text(k, "", f"optional: {k}"))
    cfg = parse_config({"action": PURPOSES[purpose], "target": f.target, "catalog": f.catalog, "prefix": f.prefix,
                        "warehouse_id": f.warehouse_id, "account_id": acc, "run_mode": RUN_MODE_OF[purpose],
                        **manual})
    # bound to the detected root: the runner never uses or removes a deployment found at any other root
    lab = runner_cls(w, spark, cfg, log=log, display=_table(display), docs_dir=os.path.join(root, "docs"),
                     bound_root=f.root, started_from="git_folder")
    lab.found = f
    wh = f.warehouse_id or "(unknown)"
    if f.problem:
        try:                                # a partly removed deployment: only a checkpoint of THIS root may resume
            lab.deployment()
        except NoDeployment:
            pass
    else:
        lab.deployment()
        lab.warehouse()
        wh = f"{lab._wh[1]} [{lab._wh[0]}]"
    src = f.source_root or "(unknown)"
    log("DEPLOYMENT (read from your bundle folder; none of this is a notebook setting)\n"
        f"  target     {f.target}" + (" (chosen in the target widget)" if choice else "") + "\n"
        + (f"  run mode   {cfg.run_label}\n" if purpose in ("run", "run_audit") else "")
        + f"  catalog    {f.catalog}  (schema {cfg.full_schema})\n"
        f"  prefix     {f.prefix}\n"
        f"  warehouse  {wh}\n"
        f"  deployed   {f.root}  (notebooks from {src})"
        + (f"\n  account    {acc}  (from {acc_from})" if f.target == "lab" and purpose != "run_audit" else "")
        + (f"\n  NOTE       {f.problem}: uninstall removes what is left" if f.problem else "")
        + ("\n  NOTE       databricks.yml has changed since this deployment (uninstall removes the deployment as "
           "deployed):\n    - " + "\n    - ".join(mism) if mism else ""))
    if src != "(unknown)" and src.rstrip("/") != str(root).rstrip("/"):
        log(f"  (the deployed notebooks are not this Git folder's: {src}; databricks.yml here matches the deployment)")
    return lab


@_cell
def preflight(lab) -> dict:
    """The preflight cell: the table of what the run cell will do. Changes nothing."""
    rep = lab.preflight()
    lab.log("Nothing changed. " + ("STOP rows above: the run cell will refuse. Fix them, then run the notebook again."
                                   if rep["blockers"] else "The run cell runs exactly this (Run all continues)."))
    return rep


@_cell
def run(lab, shown) -> str:
    """The run cell: acts only on the preflight this session's preflight cell showed."""
    if shown is None:
        raise NotConfirmed("run the preflight cell first (it shows what this cell will do)")
    return lab.run(shown=shown)


@_cell
def results(lab) -> dict:
    return {k: v for k, v in lab.results().items() if k != "rows"}


@_cell
def uninstall_plan(lab) -> dict:
    """The plan cell: what uninstall would remove. Changes nothing."""
    plan = lab.teardown(apply=False)
    lab.log("Nothing changed. To remove all of this: set the `confirm` widget at the top to true (with the default "
            "widget setting that runs the uninstall cell right away; else run that cell), then set it back to false.")
    return plan


def confirmed(dbutils) -> bool:
    """The `confirm` widget is exactly 'true'. Anything else (false, missing, unreadable) is not a confirmation."""
    try:
        return dbutils.widgets.get(CONFIRM_WIDGET) == "true"
    except Exception:  # noqa: BLE001 - no widget: not confirmed
        return False


def confirm_widget(dbutils):
    """(Re-)create the `confirm` dropdown at its default, false, if it doesn't exist (the cell after the uninstall
    cell: the widget that cell removed after a successful uninstall comes back as false)."""
    try:
        dbutils.widgets.get(CONFIRM_WIDGET)
    except Exception:  # noqa: BLE001 - absent: create it
        dbutils.widgets.dropdown(CONFIRM_WIDGET, CONFIRM_CHOICES[0], list(CONFIRM_CHOICES), CONFIRM_LABEL)


@_cell
def uninstall(lab, plan, confirm, dbutils=None) -> dict:
    """The uninstall cell: removes only with confirm is True (the `confirm` widget, see confirmed), and only what
    `plan` (the plan cell's report of this session) showed. After a successful uninstall the widget is removed, so
    the next cell re-creates it at false."""
    if plan is None:
        raise NotConfirmed("run the plan cell first (it shows what this cell would remove)")
    if confirm is not True:
        lab.log("NOT CONFIRMED: nothing was removed. This is what the uninstall would remove:\n"
                + json.dumps({k: v for k, v in plan.items() if k != "token"}, indent=1, default=str)
                + "\nTo remove it: set the `confirm` widget at the top to true, then set it back to false.")
        return {"removed": False}
    out = {"removed": True, **lab.uninstall(shown=plan)}
    if dbutils is not None:
        try:
            dbutils.widgets.remove(CONFIRM_WIDGET)        # the next cell re-creates it at false
            out["confirm_reset"] = True
        except Exception as e:  # noqa: BLE001 - e.g. a job run: say so, the uninstall itself is done
            out["confirm_reset"] = False
            lab.log(f"couldn't reset the confirm widget ({first_line(e, 100)}): set it back to false by hand")
    return out


@_cell
def evidence_check(lab) -> dict:
    """The check cell: which suite the evidence run would cover. Changes nothing."""
    return lab.evidence_check()


@_cell
def evidence(lab, shown) -> dict:
    if shown is None:
        raise NotConfirmed("run the check cell first")
    return {k: v for k, v in lab.evidence(shown=shown).items() if k != "rows"}


def exit_value(lab, **out) -> str:
    """The notebook's exit value (a job run's output): the detected deployment plus the cell results."""
    f = getattr(lab, "found", None)
    det = {k: getattr(f, k) for k in ("target", "catalog", "prefix", "warehouse_id", "root")} if f else {}
    return json.dumps({"deployment": det, **out}, default=str)[:30000]
