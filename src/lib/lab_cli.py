#!/usr/bin/env python3
"""Shell front end of the GenAI governance lab (called by ./lab). Same runner as the RUN notebook (runner.py).

  ./lab install audit|lab [--catalog C] [--prefix P] [--warehouse ID|NAME | --create-warehouse] [--account-id UUID]
                          [-p PROFILE]
      Asks for missing settings and for the SQL warehouse: a numbered list of your SQL warehouses plus, first, "Create a
      dedicated lab warehouse" (never chosen automatically; without a terminal pass exactly one of --warehouse /
      --create-warehouse). Shows the install preview, saves the settings (.databricks/lab/<target>.json, untracked),
      writes the warehouse choice (.databricks/lab/warehouse/choice.yml), then `databricks bundle validate --strict`
      and `bundle deploy`.
  ./lab preflight            what run would do (changes nothing)
  ./lab run                  preflight, confirm, then run (idempotent; resumes an unfinished suite of that mode).
                             Runs the install's own mode: LAB on a lab install, AUDIT on an audit install.
  ./lab run --audit          lab install: an AUDIT run (only the read-only workspace checks, no personas) into the same
                             tables and dashboard (--audit also for preflight and results)
  ./lab run --account-profile P
                             also collect the read-only account inventory (P-10, P-11, P-14, P-15, C-04) with an
                             account CLI profile (your own account-admin login, never a service principal); without
                             it those items are recorded as not_collected. Also for preflight.
  ./lab results              the latest successful run (else the latest finished one), MISSING / PENDING / MANUAL;
                             writes evidence/results-<target>-<suite>.csv. It says which run and whether a newer one
                             was skipped (FAILED, unfinished).
  ./lab results --run R      that run: its whole run ID or the tag the dashboard's RUN filter shows (7bf7ba)
  ./lab evidence             lab target: run the evidence job now for the latest finished suite
  ./lab uninstall [--plan]   plan, confirm, then remove everything the lab created (--plan: only the plan)

Common options: -t audit|lab (default: the target installed last), -p PROFILE (default: the one used at install),
--yes (confirm without asking; for automation).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))

from checks import lab_names  # noqa: E402
from runner import (OVERLAY_FILE, TARGETS, WAREHOUSE_CHOICES, WORKFLOW_CONFLICT, ConfigError,  # noqa: E402
                    NotConfirmed, Runner, Stop, bundle_root, dashboard_title, lab_warehouse_check, lab_warehouse_name,
                    export_rows, parse_config, render_table, rows_csv, tracked_warehouse_choices, warehouse_label)

STATE_DIR = os.path.join(".databricks", "lab")          # gitignored (.databricks/)
_PROFILE_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
COMMANDS = ("install", "preflight", "run", "results", "evidence", "uninstall")


def parse_args(argv: list) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="./lab", description="GenAI governance lab: install and run from a shell.")
    p.add_argument("command", choices=COMMANDS)
    p.add_argument("target", nargs="?", choices=TARGETS, help="install: audit or lab")
    p.add_argument("-t", "--target", dest="target_opt", choices=TARGETS, help="target (default: installed last)")
    p.add_argument("-p", "--profile", default=None, help="Databricks CLI profile (default: the one used at install)")
    p.add_argument("--catalog")
    p.add_argument("--prefix")
    wh = p.add_mutually_exclusive_group()
    wh.add_argument("--warehouse", dest="warehouse_id", help="install: an existing SQL warehouse, by ID or exact name")
    wh.add_argument("--create-warehouse", dest="create_warehouse", action="store_true",
                    help="install: let the bundle create a dedicated lab warehouse (serverless, 2X-Small, auto-stop "
                         "10 min; uninstall deletes it)")
    p.add_argument("--account-id", dest="account_id")
    p.add_argument("--manual-app-ids", dest="manual_app_ids", help="optional: existing persona application IDs")
    p.add_argument("--manual-groups", dest="manual_groups", help="optional: existing persona account groups")
    p.add_argument("--plan", action="store_true", help="uninstall: show the plan only")
    p.add_argument("--audit", action="store_true",
                   help="run / preflight / results: AUDIT mode (on a lab install: the read-only checks, no personas)")
    p.add_argument("--account-profile", dest="account_profile", default=None,
                   help="run / preflight: an account CLI profile (your own account-admin login, never a service "
                        "principal) for the read-only account inventory")
    p.add_argument("--yes", "-y", action="store_true", help="confirm without asking")
    p.add_argument("--run", dest="run_ref", default=None,
                   help="results: one run, by its run ID or its tag (default: the latest successful run)")
    a = p.parse_args(argv)
    if a.command == "evidence" and (a.target or a.target_opt) == "audit":
        p.error("the audit target has no evidence run")
    if a.command == "install" and not (a.target or a.target_opt):
        p.error("install needs a target: ./lab install audit | ./lab install lab")
    if a.command != "install" and a.create_warehouse:
        p.error("--create-warehouse is an install option")
    if a.audit and a.command not in ("run", "preflight", "results"):
        p.error("--audit is an option of run, preflight and results")
    if a.run_ref is not None and a.command != "results":
        p.error("--run is an option of results")
    if a.account_profile is not None and a.command not in ("run", "preflight"):
        p.error("--account-profile is an option of run and preflight")
    if a.account_profile is not None and (not a.account_profile or set(a.account_profile) - _PROFILE_OK):
        p.error("invalid account profile name")
    if a.target and a.target_opt and a.target != a.target_opt:
        p.error("two different targets given")
    a.target = a.target or a.target_opt
    if a.profile is not None and (not a.profile or set(a.profile) - _PROFILE_OK):
        p.error("invalid profile name")
    return a


# ---- saved settings (one file per target, plus which target was installed last) --------------
def settings_file(root: str, target: str) -> str:
    if target not in TARGETS:
        raise ValueError(f"target must be one of {', '.join(TARGETS)}")
    return os.path.join(root, STATE_DIR, f"{target}.json")


def load_settings(root: str, target: str) -> dict:
    try:
        with open(settings_file(root, target)) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}


def save_settings(root: str, target: str, settings: dict):
    path = settings_file(root, target)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(settings, f, indent=1, sort_keys=True)
    with open(os.path.join(root, STATE_DIR, "current"), "w") as f:
        f.write(target)


def current_target(root: str) -> str | None:
    try:
        with open(os.path.join(root, STATE_DIR, "current")) as f:
            t = f.read().strip()
        return t if t in TARGETS else None
    except FileNotFoundError:
        return None


def merged_settings(args, saved: dict) -> dict:
    """Command-line values win over saved ones; unknown keys are dropped."""
    out = {k: saved.get(k, "") for k in ("catalog", "prefix", "warehouse_id", "warehouse_mode", "account_id",
                                         "manual_app_ids", "manual_groups", "profile", "root")}
    for k in ("catalog", "prefix", "warehouse_id", "account_id", "manual_app_ids", "manual_groups", "profile"):
        v = getattr(args, k, None)
        if v is not None:
            out[k] = v
    return out


def config_for(command: str, target: str, s: dict, confirm: bool = False, run_mode: str = ""):
    action = {"uninstall": "uninstall", "install": "preflight"}.get(command, command)
    return parse_config({"action": action, "target": target, "catalog": s.get("catalog", ""), "run_mode": run_mode,
                         "prefix": s.get("prefix", "") or "lab", "warehouse_id": s.get("warehouse_id", ""),
                         "account_id": s.get("account_id", ""), "confirm": "yes" if confirm else "no",
                         "manual_app_ids": s.get("manual_app_ids", ""), "manual_groups": s.get("manual_groups", "")})


def bundle_commands(target: str, profile: str | None, s: dict) -> list:
    """The two bundle commands of install (argv lists; no shell). An existing warehouse is passed as warehouse_id;
    the lab's own warehouse comes from the overlay (warehouse/lab_created.yml)."""
    base = ["-t", target] + (["-p", profile] if profile else []) + \
        ["--var", f"catalog={s['catalog']}", "--var", f"prefix={s['prefix']}"]
    if s.get("warehouse_mode") != "created":
        base += ["--var", f"warehouse_id={s['warehouse_id']}"]
    return [["databricks", "bundle", "validate", "--strict", *base], ["databricks", "bundle", "deploy", *base]]


# ---- the SQL warehouse choice (never automatic) ----------------------------------------------
CREATE_ENTRY = "Create a dedicated lab warehouse (serverless, 2X-Small, auto-stop 10 min)"


def warehouse_menu(warehouses: list) -> list:
    """[('created', None), ('existing', warehouse), ...]: the create entry first, then every warehouse by name."""
    whs = sorted(warehouses, key=lambda x: (str(getattr(x, "name", "") or "").lower(), str(getattr(x, "id", ""))))
    return [("created", None)] + [("existing", x) for x in whs]


def render_menu(menu: list) -> str:
    return "\n".join(f"  {i}) " + (CREATE_ENTRY if mode == "created" else warehouse_label(x))
                     for i, (mode, x) in enumerate(menu, 1))


def find_warehouse(warehouses: list, wanted: str):
    """The warehouse whose ID is `wanted`, else the one whose name is exactly `wanted` (must be unique); else Stop."""
    hit = [x for x in warehouses if str(getattr(x, "id", "")) == wanted] or \
        [x for x in warehouses if str(getattr(x, "name", "")) == wanted]
    if len(hit) == 1:
        return hit[0]
    why = "several SQL warehouses are named" if hit else "no SQL warehouse you can see has the ID or name"
    raise Stop(f"--warehouse: {why} {wanted!r}. Your SQL warehouses:\n"
               + render_menu(warehouse_menu(warehouses)[1:]))


def choose_warehouse(args, warehouses: list, interactive: bool, read=input) -> tuple:
    """('created', None) | ('existing', warehouse). --warehouse / --create-warehouse decide; otherwise the numbered
    list is shown and read (a terminal, or one line piped on stdin). Non-interactive without either: Stop with the
    list. Nothing is ever picked automatically."""
    if args.create_warehouse:
        return "created", None
    if args.warehouse_id:
        return "existing", find_warehouse(warehouses, args.warehouse_id)
    menu = warehouse_menu(warehouses)
    if not interactive:
        raise Stop("no SQL warehouse chosen: pass --warehouse <ID or exact name> or --create-warehouse (exactly one). "
                   "Your choices:\n" + render_menu(menu))
    print("SQL warehouse for the lab (never chosen for you):\n" + render_menu(menu))
    try:
        ans = read(f"pick 1-{len(menu)}: ").strip()
    except EOFError:
        raise Stop("no SQL warehouse chosen (no answer): pass --warehouse <ID or exact name> or --create-warehouse")
    if not ans.isdigit() or not 1 <= int(ans) <= len(menu):
        raise Stop(f"invalid choice {ans!r}: a number from 1 to {len(menu)}; nothing was deployed or saved")
    return menu[int(ans) - 1]


def write_overlay(root: str, mode: str):
    """The warehouse choice for the next bundle command: a copy of warehouse/existing.yml or lab_created.yml."""
    path = os.path.join(root, OVERLAY_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    shutil.copyfile(os.path.join(ROOT, WAREHOUSE_CHOICES[mode]), path)      # from this checkout's own source
    return path


def ask(prompt: str, default: str, interactive: bool) -> str:
    if not interactive:
        return default
    v = input(f"{prompt} [{default}]: " if default else f"{prompt}: ").strip()
    return v or default


def confirmer(args):
    if args.yes:
        return lambda text: True

    def prompt(text):
        if not sys.stdin.isatty():
            return False
        return input(f"{text} [y/N] ").strip().lower() in ("y", "yes")
    return prompt


def workspace_client(profile: str | None):
    from databricks.sdk import WorkspaceClient
    return WorkspaceClient(profile=profile) if profile else WorkspaceClient()


def account_client(profile: str | None):
    """The AccountClient of --account-profile (None without it). Its login is checked by the preflight."""
    if not profile:
        return None
    from databricks.sdk import AccountClient
    try:
        return AccountClient(profile=profile)
    except Exception as e:  # noqa: BLE001
        raise Stop(f"--account-profile {profile}: {str(e).splitlines()[0][:200]}")


def export_local(root: str, target: str, rows: list) -> str | None:
    """evidence/results-<target>-<suite>.csv (+ .meta.json with its sha256); never overwrites an earlier export."""
    if not rows:
        return None
    suites = sorted({r["suite_run_id"] for r in rows if r.get("suite_run_id")})
    folder = os.path.join(root, "evidence")
    os.makedirs(folder, exist_ok=True)
    base = os.path.join(folder, f"results-{target}-{suites[0] if len(suites) == 1 else 'mixed'}")
    out, n = base + ".csv", 1
    while os.path.exists(out):
        n += 1
        out = f"{base}-{n}.csv"
    text = rows_csv(rows)
    with open(out, "w", newline="") as f:
        f.write(text)
    meta = {"target": target, "suite_run_ids": suites, "rows": len(rows),
            "sha256": hashlib.sha256(text.encode()).hexdigest()}
    with open(out[:-4] + ".meta.json", "w") as f:
        json.dump(meta, f, indent=1)
    return out


def install_preview(target: str, cfg, host: str, user: str, warehouse_note: str, mode: str = "existing") -> str:
    """What `bundle deploy` will create or update, as a table (shown before anything is deployed)."""
    n = lab_names(cfg.prefix)
    jobs = [n["jobs"]["lab_audit"]] + ([n["jobs"][k] for k in ("lab_setup", "lab_persona_clinician",
                                                              "lab_persona_pii_reader", "lab_persona_outsider",
                                                              "lab_collect", "lab_evidence", "lab_teardown")]
                                       if target == "lab" else [])
    rows = [("deploy", "target", f"{target} (bundle genai-governance-lab)"),
            ("deploy", "workspace", f"{host} as {user}"),
            ("deploy", "schema", f"{cfg.full_schema}" + (f", {cfg.tools_schema}" if target == "lab" else "")
             + " (no grants)"),
            ("deploy", "jobs", ", ".join(jobs) + (" (no run_as)" if target == "lab" else "")),
            ("deploy", "files", f"this folder's files, to the bundle folder .bundle/genai-governance-lab/{target}")]
    if target == "lab":
        rows.append(("deploy", "model service", f"{cfg.full_schema}.{n['chat']} (no grants, no rate limit)"))
    if mode == "created":
        rows.append(("deploy", "SQL warehouse", f"CREATE {lab_warehouse_name(cfg.prefix, target)}: {warehouse_note}; "
                     "the jobs and the dashboard use it; uninstall deletes it"))
    else:
        rows.append(("use", "SQL warehouse", f"EXISTING {warehouse_note} [{cfg.warehouse_id}]: never changed by the "
                     "deploy" + ("; ./lab run grants the persona groups CAN_USE on it, uninstall removes exactly "
                                 "those entries" if target == "lab" else "")))
    rows += [("deploy", "dashboard", f"{dashboard_title(cfg.prefix, target)!r} on that warehouse (bundle resource)"),
             ("later", "run", "./lab run shows its own preflight (personas, grants) and asks again"),
             ("never", "identities", "nothing identity-related is deployed: no personas, grants or ACLs")]
    return render_table(rows)


def install(args, root: str, run=subprocess.run, read=input) -> int:
    target = args.target
    tracked = tracked_warehouse_choices(root)
    if tracked:                                       # before any question, preview or saved setting
        raise Stop(f"databricks.yml already enables {', '.join(WAREHOUSE_CHOICES[k] for k in tracked)}. "
                   + WORKFLOW_CONFLICT)
    saved = load_settings(root, target)
    was_uninstalled = bool(saved.get("uninstalled"))
    s = merged_settings(args, saved)
    tty = sys.stdin.isatty() and not args.yes
    s["catalog"] = ask("catalog (existing; you need CREATE SCHEMA on it)", s["catalog"] or "main", tty)
    s["prefix"] = ask("prefix (names everything the lab creates)", s["prefix"] or "lab", tty)
    if target == "lab":
        s["account_id"] = ask("account ID (Account console > profile menu; blank = from the CLI profile)",
                              s["account_id"], tty)
    s["warehouse_id"] = ""
    config_for("install", target, {**s, "warehouse_id": ""})   # validates every value before anything runs
    if shutil.which("databricks") is None:
        raise Stop("the Databricks CLI is needed: https://docs.databricks.com/dev-tools/cli/install")
    w = workspace_client(s["profile"] or None)
    try:
        whs = list(w.warehouses.list())
    except Exception as e:  # noqa: BLE001
        raise Stop(f"couldn't list your SQL warehouses ({str(e).splitlines()[0][:150]})")
    mode, wh = choose_warehouse(args, whs, interactive=not args.yes, read=read)
    me = w.current_user.me()
    if mode == "created":
        admin = any(getattr(g, "display", None) == "admins" for g in (getattr(me, "groups", None) or []))
        why = lab_warehouse_check(w, admin, me)
        if why:
            raise Stop(f"the lab's own warehouse can't be created: {why} (--warehouse <ID or name>)")
        note = "serverless, 2X-Small, 1 cluster, auto-stop 10 min, tag genai_governance_lab"
    else:
        s["warehouse_id"], note = str(wh.id), warehouse_label(wh)
    s["warehouse_mode"] = mode
    if target == "lab" and not s["account_id"]:
        s["account_id"] = str(getattr(w.config, "account_id", "") or "")
    cfg = config_for("install", target, s)
    print(f"INSTALL PREVIEW (nothing deployed yet)\n"
          f"{install_preview(target, cfg, w.config.host, me.user_name, note, mode)}"
          + (f"\naccount ID: {cfg.account_id or '(not set: ./lab run will stop until it is given)'}"
             if target == "lab" else ""))
    if not confirmer(args)(f"deploy the {target} target as shown above?"):
        raise NotConfirmed("install not confirmed: nothing was deployed or saved")
    # the deployment root this install deploys to (the default root_path for this user): every later command is bound
    # to exactly this root and never acts on a deployment found anywhere else
    s["root"] = bundle_root(me.user_name, target)
    save_settings(root, target, s)
    stale = os.path.join(root, ".databricks", "bundle", target)
    if was_uninstalled and os.path.isdir(stale):
        shutil.rmtree(stale)                         # the cache of a removed deployment: force a full file sync
    lab = Runner(w, None, config_for("preflight", target, s), bound_root=s["root"])
    try:
        before = lab.installed_inventory()            # the deployment record before this deploy (None: first one)
    except Exception:  # noqa: BLE001 - then the seal below can't be bound to this deploy and is skipped
        before = False
    write_overlay(root, mode)
    for cmd in bundle_commands(target, s["profile"] or None, {"catalog": cfg.catalog, "prefix": cfg.prefix,
                                                              "warehouse_id": cfg.warehouse_id,
                                                              "warehouse_mode": mode}):
        print("$ " + " ".join(cmd))
        if run(cmd, cwd=root).returncode != 0:
            raise Stop(f"`{' '.join(cmd[:3])}` failed (output above); nothing else was done")
    # Seal exactly what this deploy wrote: the deployment record read right after it (same deployment ID, seq
    # advanced, same checksum when sealed, every entry in this checkout). A failure never undoes the deploy:
    # ./lab run's preflight then shows the inventory and asks before sealing.
    try:
        if before is False:
            raise Stop("the deployment record before the deploy wasn't readable")
        print("bundle inventory: " + lab.reseal_after_install(lab.installed_inventory(), before))
    except Exception as e:  # noqa: BLE001 - the deploy itself succeeded
        print(f"bundle inventory: not sealed; ./lab run shows the inventory and asks before sealing:\n  {e}")
    if mode == "created":
        try:                                          # remember the warehouse the bundle created for this install
            s["warehouse_id"] = str(Runner(w, None, config_for("preflight", target, {**s, "warehouse_id": ""}),
                                           bound_root=s["root"]).deployment().warehouse_id or "")
            save_settings(root, target, s)
            print(f"SQL warehouse: created {lab_warehouse_name(cfg.prefix, target)} [{s['warehouse_id']}]")
        except Exception as e:  # noqa: BLE001 - ./lab run reads the deployed warehouse anyway
            print(f"SQL warehouse: created; its ID wasn't read back ({e})")
    print("installed. Next: ./lab run   (it shows what it will do and asks before changing anything)")
    return 0


def main(argv: list, root: str = ROOT) -> int:
    args = parse_args(argv)
    try:
        if args.command == "install":
            return install(args, root)
        target = args.target or current_target(root)
        if not target:
            raise Stop("nothing installed from this folder yet: ./lab install audit | ./lab install lab")
        s = merged_settings(args, load_settings(root, target))
        if not s.get("catalog"):
            raise Stop(f"no saved settings for the {target} target: ./lab install {target}")
        cfg = config_for(args.command if not (args.command == "uninstall" and args.plan) else "uninstall-plan",
                         target, s, run_mode="AUDIT" if args.audit else "")
        # bound to the root ./lab install recorded (settings of an earlier version: this user's default bundle root)
        r = Runner(workspace_client(s.get("profile") or None), None, cfg, confirm=confirmer(args),
                   bound_root=s.get("root") or None, account=account_client(args.account_profile))
        if args.command == "preflight":
            r.preflight()
        elif args.command == "run":
            r.run()
        elif args.command == "evidence":
            r.evidence()
        elif args.command == "results":
            res = r.results(run_ref=args.run_ref)
            out = export_local(root, target, export_rows(res["rows"], res.get("detail_rows") or []))
            if out:
                print(f"exported to {out}")
        elif args.command == "uninstall" and args.plan:
            r.teardown(apply=False)
        else:
            r.uninstall()
            stale = os.path.join(root, ".databricks", "bundle", target)
            if os.path.isdir(stale):
                shutil.rmtree(stale)             # local cache of the removed deployment
            save_settings(root, target, {**load_settings(root, target), "uninstalled": True})
        return 0
    except ConfigError as e:
        print(f"lab: {e}", file=sys.stderr)
        return 2
    except NotConfirmed as e:
        print(f"lab: {e}", file=sys.stderr)
        return 1
    except Stop as e:
        print(f"STOP: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
