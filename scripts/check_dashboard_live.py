#!/usr/bin/env python3
"""Read-only live check of the results dashboard's SQL against an installed lab's results schema: what the offline
test (src/lib/test_dashboard_sql.py, SQLite) can't show. Only SELECT / WITH statements are sent; nothing is written.

1. Every dataset of src/dashboards/results.lvdash.json runs with its default parameters (the run pickers': their
   explicit default option, listed first in their options; it selects what an empty value selects).
2. Per mode: the RUN options are exactly the register's runs of that mode, newest first, every label unique; each
   label selects exactly its own run (selection, results); the run history has one row per run. Printed: each
   label's status and the default run (empty RUN: the latest SUCCESS run, else the latest finished one).
4. Compare: its BASE RUN / COMPARE RUN options are every run (both modes), each label picks exactly its run (the
   same label twice shows the same-run row); the defaults per MODE and the newest two runs, printed.
3. The time conversion the dashboard uses (gen_dashboard.LOCAL) on literals: UTC instants around DST changes
   (Europe/Berlin, America/New_York) and in zones without DST, against Python's zoneinfo, in the warehouse's default
   session and, with databricks-sql-connector installed, in sessions whose time zone is UTC, Asia/Singapore,
   Europe/Berlin and America/New_York (SET TIME ZONE applies to that session only); in those sessions the RUN
   options and the run history's labels and start times must equal the default session's.

Usage: python3 scripts/check_dashboard_live.py --profile <cli profile> --warehouse <id> --catalog <c> --schema <s>
Exit 0 when every check passes, 1 otherwise.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import zoneinfo

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gen_dashboard as G  # noqa: E402

DASH = json.load(open(os.path.join(ROOT, "src", "dashboards", "results.lvdash.json")))
READ_ONLY = re.compile(r"^\s*(WITH|SELECT)\b", re.I)
INSTANTS = ["2026-03-29 00:59:59", "2026-03-29 01:00:00", "2026-03-29 02:00:00", "2026-10-25 00:30:00",
            "2026-10-25 01:30:00", "2026-03-08 06:59:00", "2026-03-08 07:00:00", "2026-11-01 05:30:00",
            "2026-11-01 06:30:00", "2026-12-16 10:16:37"]
ZONES = ["Europe/Berlin", "America/New_York", "Asia/Singapore", "UTC"]
SESSIONS = ["UTC", "Asia/Singapore", "Europe/Berlin", "America/New_York"]


def expected(instant, tz):
    t = dt.datetime.fromisoformat(instant).replace(tzinfo=dt.timezone.utc)
    return t.astimezone(zoneinfo.ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M:%S")


def conversion_sql():
    cols = []
    for i, inst in enumerate(INSTANTS):
        for j, tz in enumerate(ZONES):
            expr = G.LOCAL.format(tz=f"'{tz}'", col=f"TIMESTAMP'{inst}+00:00'")
            cols.append(f"substr(string({expr}), 1, 19) AS c{i}_{j}")           # as the dashboard cuts it
    return "SELECT current_timezone() AS session_tz, " + ", ".join(cols)


def check_conversion(rows, where, problems):
    row = rows[0]
    n = 0
    for i, inst in enumerate(INSTANTS):
        for j, tz in enumerate(ZONES):
            got, want = row[f"c{i}_{j}"], expected(inst, tz)
            n += 1
            if got != want:
                problems.append(f"{where}: {inst}Z in {tz}: got {got}, expected {want}")
    print(f"  conversion in {where} (session {row['session_tz']}): {n} cases checked")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for a in ("--profile", "--warehouse", "--catalog", "--schema"):
        ap.add_argument(a, required=True)
    args = ap.parse_args()
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.service.sql import StatementParameterListItem as P
    w = WorkspaceClient(profile=args.profile)
    problems = []

    def q(sql, params=None):
        assert READ_ONLY.match(sql), "read-only statements only"
        ps = [P(name=k, value=v, type="STRING") for k, v in (params or {}).items() if ":" + k in sql]
        r = w.statement_execution.execute_statement(statement=sql, warehouse_id=args.warehouse, catalog=args.catalog,
                                                    schema=args.schema, parameters=ps, wait_timeout="50s")
        if str(r.status.state).split(".")[-1] != "SUCCEEDED":
            raise RuntimeError((r.status.error.message if r.status.error else str(r.status.state))[:300])
        names = [c.name for c in r.manifest.schema.columns]
        return [dict(zip(names, x)) for x in (r.result.data_array or [])] if r.result else []

    def ds(name, **params):
        sql = "".join(next(d for d in DASH["datasets"] if d["name"] == name)["queryLines"])
        return q(sql, {k: params.get(k, G.PARAM_DEFAULTS.get(k, ""))
                       for k in ("mode", "run", "run_id", "base_run", "compare_run")})

    def opts_of(name, col, kw, **params):
        """A picker's options without its default option, which must come first (and only there)."""
        got = [o[col] for o in ds(name, **params)]
        if not got or got[0] != G.PARAM_DEFAULTS[kw] or G.PARAM_DEFAULTS[kw] in got[1:]:
            problems.append(f"{name} {params}: the default option {G.PARAM_DEFAULTS[kw]!r} is not first: {got[:2]}")
        return got[1:]

    print("1. every dataset with its defaults")
    for d in DASH["datasets"]:
        try:
            print(f"  {d['name']}: {len(ds(d['name']))} rows")
        except RuntimeError as e:
            problems.append(f"dataset {d['name']}: {e}")
    print("2. RUN options, selection and run history per mode")
    reg = q("SELECT run_id, CASE upper(mode) WHEN 'LAB' THEN 'LAB' WHEN 'DEMO' THEN 'LAB' ELSE 'AUDIT' END AS m, "
            "started_at FROM suite_runs ORDER BY started_at DESC, run_id DESC")
    shown = {}                                         # (mode, dataset) -> what the default session shows
    for mode in sorted({r["m"] for r in reg}):
        want = [r["run_id"] for r in reg if r["m"] == mode]
        opts = opts_of("run_options", "run_label", "run", mode=mode)
        picked = []
        for label in opts:
            sel = ds("selection", mode=mode, run=label)
            res = {r["suite_run_id"] for r in ds("results", mode=mode, run=label)}
            picked.append(sel[0]["run_id"] if len(sel) == 1 else None)
            if len(sel) != 1 or (res and res != {sel[0]["run_id"]}):
                problems.append(f"{mode}: label {label!r} selects {[s['run_id'] for s in sel]}, results {res}")
        hrows = ds("run_history", mode=mode)
        hist = [h["run_id"] for h in hrows]
        shown[(mode, "run_options")] = [(G.RUN_DEFAULT,)] + [(o,) for o in opts]
        shown[(mode, "run_history")] = [(h["run"], h["started_iso"]) for h in hrows]
        print(f"  {mode}: {len(want)} runs, {len(opts)} options ({len(set(opts))} distinct), history {len(hist)} rows")
        for o, rid in zip(opts, picked):
            print(f"    {o}  [{ds('selection', mode=mode, run=o)[0]['status'] if rid else '?'}]")
        d = ds("selection", mode=mode)
        print(f"    default ({G.RUN_DEFAULT}): {d[0]['run'] if d else None} [{d[0]['status'] if d else None}]")
        if [x["run_id"] for x in d] != [x["run_id"] for x in ds("selection", mode=mode, run="")]:
            problems.append(f"{mode}: the RUN default option selects another run than an empty RUN")
        if picked != want or len(set(opts)) != len(opts):
            problems.append(f"{mode}: options select {picked}, the register has {want}")
        if hist != want:
            problems.append(f"{mode}: run history {hist}, the register has {want}")
    print("3. time conversion (gen_dashboard.LOCAL) around DST, in several session time zones")
    check_conversion(q(conversion_sql()), "the default session", problems)
    try:
        from databricks import sql as dbsql
    except ImportError:
        print("  SKIP session time zones: pip install databricks-sql-connector to check them")
    else:
        cfg = w.config
        with dbsql.connect(server_hostname=cfg.host.replace("https://", ""),
                           http_path=f"/sql/1.0/warehouses/{args.warehouse}",
                           credentials_provider=lambda: cfg.authenticate, catalog=args.catalog,
                           schema=args.schema) as c:
            for tz in SESSIONS:
                with c.cursor() as cur:
                    cur.execute(f"SET TIME ZONE '{tz}'")       # this session only
                    cur.execute(conversion_sql())
                    names = [d[0] for d in cur.description]
                    check_conversion([dict(zip(names, cur.fetchone()))], f"session {tz}", problems)
                    for (mode, name), want in sorted(shown.items()):
                        sql = "".join(next(d for d in DASH["datasets"] if d["name"] == name)["queryLines"])
                        assert READ_ONLY.match(sql)
                        cur.execute(sql, {"mode": mode, "run": "", "run_id": ""})
                        names = [d[0] for d in cur.description]
                        rows = [dict(zip(names, r)) for r in cur.fetchall()]
                        got = [(r["run_label"],) if name == "run_options" else (r["run"], r["started_iso"])
                               for r in rows]
                        if got != want:
                            problems.append(f"session {tz}: {name} ({mode}) shows {got}, default session {want}")
                    print(f"  session {tz}: RUN options and run history equal the default session's")
    print("4. Compare: BASE RUN / COMPARE RUN options, defaults, every label picks its own run, an explicit pair")
    labels = opts_of("compare_run_options", "cmp_label", "compare_run")
    if opts_of("base_run_options", "cmp_label", "base_run") != labels:
        problems.append("compare options: BASE RUN and COMPARE RUN list different runs")
    if len(labels) != len(reg) or len(set(labels)) != len(labels):
        problems.append(f"compare options: {len(labels)} labels ({len(set(labels))} distinct), {len(reg)} runs")

    def show(head, rows, what):
        print(f"  {what}:")
        for h in head:
            print(f"    {h['role']}: {h['run']} [{h['status']}] {h['chosen_by']} PASS {h['pass']} FAIL {h['fail']} "
                  f"SKIP {h['skip']} MISSING {h['missing']}{' NOTE ' + h['note'] if h['note'] else ''}")
        counts = {}
        for r in rows:
            counts[r["change"]] = counts.get(r["change"], 0) + 1
        print(f"    changes: {counts}")
    for mode in [""] + sorted({r["m"] for r in reg}):
        head = ds("compare_runs", mode=mode)
        show(head, ds("compare", mode=mode), f"defaults (MODE {mode or 'empty'})")
        if head != ds("compare_runs", mode=mode, base_run="", compare_run=""):
            problems.append(f"compare (MODE {mode or 'empty'}): the default options pick another pair than empty")
    for label, r in zip(labels, reg):
        head = ds("compare_runs", compare_run=label, base_run=label)
        if [(h["run_id"], h["chosen_by"]) for h in head] != [(r["run_id"], G.PICKED_BY[True])] * 2:
            problems.append(f"compare: label {label!r} picks {[h['run_id'] for h in head]}, expected {r['run_id']}")
        same = ds("compare", compare_run=label, base_run=label)
        if [x["change"] for x in same] != [G.SAME_RUN]:
            problems.append(f"compare: same run {label!r} shows {len(same)} rows, not the same-run row")
    if len(labels) >= 2:
        show(ds("compare_runs", base_run=labels[1], compare_run=labels[0]),
             ds("compare", base_run=labels[1], compare_run=labels[0]), f"picked {labels[1]!r} -> {labels[0]!r}")
    for p in problems:
        print("FAIL", p)
    print("check_dashboard_live:", "FAILED" if problems else "clean", f"({len(problems)} problem(s))")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
