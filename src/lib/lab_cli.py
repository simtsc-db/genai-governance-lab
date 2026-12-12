#!/usr/bin/env python3
"""Shell front end of the GenAI governance lab (called by ./lab). Same runner as the RUN notebook (runner.py).

  ./lab install audit|lab [--catalog C] [--prefix P] [--warehouse ID] [--account-id UUID] [-p PROFILE]
      Asks for missing settings, picks the first available serverless warehouse if none is given, saves the settings
      (.databricks/lab/<target>.json, untracked), then `databricks bundle validate --strict` and `bundle deploy`.
  ./lab preflight            what run would do (changes nothing)
  ./lab run                  preflight, confirm, then run (idempotent; resumes an unfinished suite)
  ./lab results              latest suite, MISSING / PENDING / MANUAL; writes evidence/results-<target>-<suite>.csv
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
from runner import (TARGETS, ConfigError, NotConfirmed, Runner, Stop, dashboard_title, parse_config,  # noqa: E402
                    pick_warehouse, render_table, rows_csv)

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
    p.add_argument("--warehouse", dest="warehouse_id", help="serverless SQL warehouse ID (blank: first available)")
    p.add_argument("--account-id", dest="account_id")
    p.add_argument("--manual-app-ids", dest="manual_app_ids", help="optional: existing persona application IDs")
    p.add_argument("--manual-groups", dest="manual_groups", help="optional: existing persona account groups")
    p.add_argument("--plan", action="store_true", help="uninstall: show the plan only")
    p.add_argument("--yes", "-y", action="store_true", help="confirm without asking")
    a = p.parse_args(argv)
    if a.command == "evidence" and (a.target or a.target_opt) == "audit":
        p.error("the audit target has no evidence run")
    if a.command == "install" and not (a.target or a.target_opt):
        p.error("install needs a target: ./lab install audit | ./lab install lab")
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
    out = {k: saved.get(k, "") for k in ("catalog", "prefix", "warehouse_id", "account_id", "manual_app_ids",
                                         "manual_groups", "profile")}
    for k in ("catalog", "prefix", "warehouse_id", "account_id", "manual_app_ids", "manual_groups", "profile"):
        v = getattr(args, k, None)
        if v is not None:
            out[k] = v
    return out


def config_for(command: str, target: str, s: dict, confirm: bool = False):
    action = {"uninstall": "uninstall", "install": "preflight"}.get(command, command)
    return parse_config({"action": action, "target": target, "catalog": s.get("catalog", ""),
                         "prefix": s.get("prefix", "") or "lab", "warehouse_id": s.get("warehouse_id", ""),
                         "account_id": s.get("account_id", ""), "confirm": "yes" if confirm else "no",
                         "manual_app_ids": s.get("manual_app_ids", ""), "manual_groups": s.get("manual_groups", "")})


def bundle_commands(target: str, profile: str | None, s: dict) -> list:
    """The two bundle commands of install (argv lists; no shell)."""
    base = ["-t", target] + (["-p", profile] if profile else []) + \
        ["--var", f"catalog={s['catalog']}", "--var", f"prefix={s['prefix']}"]
    return [["databricks", "bundle", "validate", "--strict", *base], ["databricks", "bundle", "deploy", *base]]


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


def install_preview(target: str, cfg, host: str, user: str, warehouse_note: str) -> str:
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
    rows += [("later", "warehouse", f"{cfg.warehouse_id}: {warehouse_note} (used by ./lab run)"),
             ("later", "run", f"./lab run shows its own preflight (personas, grants, dashboard "
                             f"{dashboard_title(cfg.prefix, target)!r}) and asks again"),
             ("never", "identities", "nothing identity-related is deployed: no personas, grants or ACLs")]
    return render_table(rows)


def install(args, root: str, run=subprocess.run) -> int:
    target = args.target
    if not args.yes and not sys.stdin.isatty():
        raise Stop("./lab install is interactive; without a terminal, pass the settings and --yes")
    saved = load_settings(root, target)
    was_uninstalled = bool(saved.get("uninstalled"))
    s = merged_settings(args, saved)
    tty = sys.stdin.isatty() and not args.yes
    s["catalog"] = ask("catalog (existing; you need CREATE SCHEMA on it)", s["catalog"] or "main", tty)
    s["prefix"] = ask("prefix (names everything the lab creates)", s["prefix"] or "lab", tty)
    if target == "lab":
        s["account_id"] = ask("account ID (Account console > profile menu; blank = from the CLI profile)",
                              s["account_id"], tty)
    s["warehouse_id"] = ask("SQL warehouse ID (blank = first available serverless)", s["warehouse_id"], tty)
    cfg = config_for("install", target, s)          # validates every value before anything runs
    if shutil.which("databricks") is None:
        raise Stop("the Databricks CLI is needed: https://docs.databricks.com/dev-tools/cli/install")
    w = workspace_client(s["profile"] or None)
    wid, note = pick_warehouse(list(w.warehouses.list()), cfg.warehouse_id)
    if not wid:
        raise Stop(note)
    s["warehouse_id"] = wid
    if target == "lab" and not s["account_id"]:
        s["account_id"] = str(getattr(w.config, "account_id", "") or "")
    cfg = config_for("install", target, s)
    me = w.current_user.me()
    print(f"INSTALL PREVIEW (nothing deployed yet)\n{install_preview(target, cfg, w.config.host, me.user_name, note)}"
          + (f"\naccount ID: {cfg.account_id or '(not set: ./lab run will stop until it is given)'}"
             if target == "lab" else ""))
    if not confirmer(args)(f"deploy the {target} target as shown above?"):
        raise NotConfirmed("install not confirmed: nothing was deployed or saved")
    save_settings(root, target, s)
    stale = os.path.join(root, ".databricks", "bundle", target)
    if was_uninstalled and os.path.isdir(stale):
        shutil.rmtree(stale)                         # the cache of a removed deployment: force a full file sync
    lab = Runner(w, None, config_for("preflight", target, s))
    try:
        before = lab.installed_inventory()            # the deployment record before this deploy (None: first one)
    except Exception:  # noqa: BLE001 - then the seal below can't be bound to this deploy and is skipped
        before = False
    for cmd in bundle_commands(target, s["profile"] or None, {"catalog": cfg.catalog, "prefix": cfg.prefix}):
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
                         target, s)
        r = Runner(workspace_client(s.get("profile") or None), None, cfg, confirm=confirmer(args))
        if args.command == "preflight":
            r.preflight()
        elif args.command == "run":
            r.run()
        elif args.command == "evidence":
            r.evidence()
        elif args.command == "results":
            out = export_local(root, target, r.results()["rows"])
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
