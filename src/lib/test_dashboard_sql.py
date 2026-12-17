"""The results dashboard's RUN filter, run selection, run history, Results and Compare, evaluated offline: the
generated dataset SQL runs on an in-memory SQLite database (the Spark functions it uses are registered as Python
functions). Regressions: every run of the selected mode is an option, newest first, an unfinished one too; every label
names exactly one run (two runs in the same second, a repeated DST hour) and selecting it shows that run; the empty
default is the latest successful run of the mode (a FAILED run only when there is no successful one, still selectable
and marked FAILED); times are shown in the latest run's display zone (UTC when it has
none); an unfinished run's results are marked partial. Compare: any two runs (BASE RUN / COMPARE RUN, either mode),
its defaults, the same run picked twice, a test in only one run.

What SQLite can't show, and how it is covered instead:
* Session time zones and Spark's own timestamp functions. Here `convert_timezone(..., timestampadd(MICROSECOND,
  unix_micros(x), ...))` is replaced by one Python function (UTC instant -> wall clock in the zone, zoneinfo DST
  rules); the expression itself is asserted textually, and its text is cut from string() (never date_format). That
  it is correct on Databricks under any session time zone (incl. DST gaps and overlaps) is checked live, read-only,
  by scripts/check_dashboard_live.py.
* QUALIFY, FULL OUTER JOIN (SQLite 3.31), IS DISTINCT FROM, left(): rewritten to equivalents (QUALIFY -> a filtered
  subquery; FULL -> LEFT, equal here because every fixture result is a catalogue test; Compare joins the two runs
  without FULL OUTER JOIN, so a test in only one of them is covered). The rewrites are listed in _sqlite().
* Lakeview itself (filter widgets, caching, rendering): not testable offline.
"""
import datetime as dt
import json
import os
import re
import sqlite3
import zoneinfo

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
DASH = json.load(open(os.path.join(REPO, "src", "dashboards", "results.lvdash.json")))
REG_TZ = "get_json_object(to_json(struct(*)), '$.display_timezone')"
LOCAL_RE = re.compile(r"convert_timezone\('UTC', ([^,]+), timestampadd\(MICROSECOND, unix_micros\((.+?)\), "
                      r"TIMESTAMP_NTZ'1970-01-01 00:00:00'\)\)")
COLS = ("run_id, mode, started_at, finished_at, status, run_by, started_from, warehouse, git_commit, bundle_seq, "
        "n_pass, n_fail, n_skip, n_manual, n_info, n_pending, n_missing")
NOW = "2026-12-16 12:00:00"                     # current_timestamp() (UTC)
# every parameter's default as the dashboard declares it (one per keyword): the run pickers' explicit default options
PARAM_DEFAULT = {p["keyword"]: p["defaultSelection"]["values"]["values"][0]["value"]
                 for d in DASH["datasets"] for p in d.get("parameters", ())}
OPTS_LABEL = {"run_options": ("run", "run_label"), "base_run_options": ("base_run", "cmp_label"),
              "compare_run_options": ("compare_run", "cmp_label")}
PICKED, DEFAULT = "you picked it", "default (no run picked)"


def _ts(v):
    return dt.datetime.fromisoformat(v) if v else None


def _to_local(v, tz):
    """The dashboard's LOCAL expression: a stored instant (UTC here) as wall-clock time in `tz`."""
    t = _ts(v)
    if t is None:
        return None
    return t.replace(tzinfo=dt.timezone.utc).astimezone(zoneinfo.ZoneInfo(tz)).replace(tzinfo=None).isoformat(" ")


def _db(rows, results=(), catalogue=(), with_tz_column=True):
    db = sqlite3.connect(":memory:")
    db.create_function("to_local", 2, _to_local)
    db.create_function("string", 1, lambda v: None if v is None else str(v))
    db.create_function("concat", -1, lambda *a: None if any(x is None for x in a) else "".join(map(str, a)))
    db.create_function("now_ts", 0, lambda: NOW)
    db.create_function("unix_timestamp", 1, lambda v: _ts(v).replace(tzinfo=dt.timezone.utc).timestamp() if v else None)
    db.create_function("split", 2, lambda v, sep: json.dumps((v or "").split(sep)))
    db.create_function("array_contains", 2, lambda arr, x: int(x in json.loads(arr)))
    db.execute("CREATE TABLE test_catalogue (test_id, persona, layer, title, expected, modes, source)")
    db.execute("CREATE TABLE test_results (run_id, test_id, persona, layer, title, status, expected, observed, "
               "doc_url, ts)")
    for c in catalogue:
        db.execute("INSERT INTO test_catalogue VALUES (?,?,?,?,?,?,?)", c)
    for r in results:
        db.execute("INSERT INTO test_results (run_id, test_id, persona, layer, title, status, observed, ts) "
                   "VALUES (?,?,?,?,?,?,?,?)", r)
    cols = COLS + (", display_timezone" if with_tz_column else "")
    db.execute(f"CREATE TABLE suite_runs ({cols})")
    for r in rows:
        vals = [r.get(c.strip()) for c in cols.split(",")]
        db.execute(f"INSERT INTO suite_runs VALUES ({','.join('?' * len(vals))})", vals)
    return db


def _sql(name):
    return "".join(next(d for d in DASH["datasets"] if d["name"] == name)["queryLines"])


def _sqlite(sql, with_tz_column=True):
    """The dataset SQL rewritten for SQLite (see the module docstring)."""
    assert REG_TZ in sql                       # read without naming the column (an earlier register lacks it)
    sql = sql.replace(REG_TZ, "display_timezone" if with_tz_column else "NULL")
    n = len(LOCAL_RE.findall(sql))
    sql = LOCAL_RE.sub(r"to_local(\2, \1)", sql)
    assert n and "unix_micros" not in sql and "convert_timezone" not in sql
    sql = sql.replace("current_timestamp()", "now_ts()")
    assert "date_format" not in sql            # it would cast the wall clock back through the session time zone
    qualify = (r"SELECT ([^\n]*?) FROM test_results([^\n]*)\n\s*"
               r"QUALIFY (row_number\(\) OVER \((?:[^()]|\([^()]*\))*\)) = 1")
    sql = re.sub(qualify, r"SELECT * FROM (SELECT \1, \3 AS rn_ FROM test_results\2) WHERE rn_ = 1", sql)
    assert "QUALIFY" not in sql
    sql = sql.replace("FULL OUTER JOIN", "LEFT JOIN").replace("IS DISTINCT FROM", "IS NOT")
    return sql.replace("CASE left(test_id, 1)", "CASE substr(test_id, 1, 1)")


def _query(db, name, with_tz_column=True, **params):
    sql = _sqlite(_sql(name), with_tz_column)
    args = {k: params.get(k, PARAM_DEFAULT.get(k, "")) for k in ("mode", "run", "run_id", "base_run", "compare_run")
            if ":" + k in sql}
    cur = db.execute(sql, args)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _opts(db, name, with_tz_column=True, **params):
    """A picker's options: its default option first (asserted), then the runs' labels."""
    kw, col = OPTS_LABEL[name]
    got = [o[col] for o in _query(db, name, with_tz_column, **params)]
    assert got[0] == PARAM_DEFAULT[kw] and got[0] not in got[1:], got
    return got[1:]


def _run(run_id, mode, start, end, status="SUCCESS", tz=None, n_pass=1):
    return {"run_id": run_id, "mode": mode, "started_at": start, "finished_at": end, "status": status,
            "run_by": "u", "started_from": "shell", "n_pass": n_pass, "display_timezone": tz}


TWO_LAB = [_run("suite-20261216T035818Z-ff98fd", "LAB", "2026-12-16 03:58:32", "2026-12-16 04:18:58"),
           _run("suite-20261216T101633Z-d82bce", "LAB", "2026-12-16 10:16:37", "2026-12-16 10:35:11")]
CAT = [("A-01", "clinician", 4, "Genie answers", "allowed", "demo", "persona"),
       ("P-01", "admin", 1, "Region", "ap-southeast-1", "demo,audit", "audit")]


def test_dsql_two_runs_of_a_mode_are_both_run_options_newest_first():
    db = _db(TWO_LAB)
    opts = _opts(db, "run_options")
    assert opts == ["2026-12-16 10:16 UTC · d82bce", "2026-12-16 03:58 UTC · ff98fd"]
    sel = _query(db, "selection")[0]                                       # empty default: the latest
    assert (sel["run_id"], sel["run"], sel["previous_run"]) == (TWO_LAB[1]["run_id"], opts[0], opts[1])
    older = _query(db, "selection", run=opts[1])[0]                        # the older one is selectable
    assert older["run_id"] == TWO_LAB[0]["run_id"] and older["previous_run"] is None
    hist = _query(db, "run_history")
    assert [h["run_id"] for h in hist] == [TWO_LAB[1]["run_id"], TWO_LAB[0]["run_id"]]   # one row per run
    assert [h["started_iso"] for h in hist] == ["2026-12-16T10:16:37", "2026-12-16T03:58:32"]


def test_dsql_two_runs_in_the_same_second_each_select_their_own_run():
    rows = [_run("suite-x-aaa111", "LAB", "2026-12-16 10:16:37.100", "2026-12-16 10:30:00", tz="Asia/Singapore"),
            _run("suite-x-bbb222", "LAB", "2026-12-16 10:16:37.900", "2026-12-16 10:31:00", tz="Asia/Singapore")]
    res = [("suite-x-aaa111", "A-01", "clinician", 4, "Genie answers", "PASS", "ok a", "2026-12-16 10:20:00"),
           ("suite-x-bbb222", "A-01", "clinician", 4, "Genie answers", "FAIL", "bad b", "2026-12-16 10:21:00")]
    db = _db(rows, res, CAT)
    opts = _opts(db, "run_options")
    assert opts == ["2026-12-16 18:16 Asia/Singapore · bbb222", "2026-12-16 18:16 Asia/Singapore · aaa111"]
    assert len(set(opts)) == 2
    for label, rid, status in ((opts[0], "suite-x-bbb222", "FAIL"), (opts[1], "suite-x-aaa111", "PASS")):
        assert [s["run_id"] for s in _query(db, "selection", run=label)] == [rid]
        got = {(r["test_id"], r["persona"]): r for r in _query(db, "results", run=label)}
        assert got[("A-01", "clinician")]["status"] == status and got[("A-01", "clinician")]["suite_run_id"] == rid
    cmp = _query(db, "compare")                                          # default: the later vs the earlier
    assert [(c["test_id"], c["base_status"], c["compare_status"], c["change"]) for c in cmp] == \
        [("A-01", "PASS", "FAIL", "new FAIL"), ("P-01", "MISSING", "MISSING", "unchanged")]   # changes first
    assert [c["changed"] for c in cmp] == [1, 0]


def test_dsql_colliding_tags_use_the_whole_run_id():
    rows = [_run("suite-a-cafe01", "LAB", "2026-12-16 10:16:10", "2026-12-16 10:20:00"),
            _run("suite-b-cafe01", "LAB", "2026-12-16 10:16:50", "2026-12-16 10:21:00")]
    opts = _opts(_db(rows), "run_options")
    assert opts == ["2026-12-16 10:16 UTC · suite-b-cafe01", "2026-12-16 10:16 UTC · suite-a-cafe01"]
    assert [s["run_id"] for s in _query(_db(rows), "selection", run=opts[1])] == ["suite-a-cafe01"]


def test_dsql_dst_gap_and_repeated_hour_in_the_display_zone():
    rows = [_run("suite-g-000001", "LAB", "2026-03-29 02:00:00", "2026-03-29 02:10:00", tz="Europe/Berlin"),
            _run("suite-o-000002", "LAB", "2026-10-25 00:30:00", "2026-10-25 00:40:00", tz="Europe/Berlin"),
            _run("suite-o-000003", "LAB", "2026-10-25 01:30:00", "2026-10-25 01:40:00", tz="Europe/Berlin")]
    db = _db(rows)
    opts = _opts(db, "run_options")
    # 02:00Z on the spring-forward day is 04:00 CEST; 00:30Z and 01:30Z on the fall-back day are both 02:30 local
    assert opts == ["2026-10-25 02:30 Europe/Berlin · 000003", "2026-10-25 02:30 Europe/Berlin · 000002",
                    "2026-03-29 04:00 Europe/Berlin · 000001"]
    assert [_query(db, "selection", run=o)[0]["run_id"] for o in opts] == \
        ["suite-o-000003", "suite-o-000002", "suite-g-000001"]


def test_dsql_zone_is_the_latest_runs_only():
    sg_then_utc = [dict(TWO_LAB[0], display_timezone="Asia/Singapore"), dict(TWO_LAB[1], display_timezone="UTC")]
    assert _query(_db(sg_then_utc), "selection")[0]["time_zone"] == "UTC"          # the runner recorded UTC
    sg_then_none = [dict(TWO_LAB[0], display_timezone="Asia/Singapore"), TWO_LAB[1]]
    assert _query(_db(sg_then_none), "selection")[0]["time_zone"] == "UTC"         # latest has none: UTC
    utc_then_sg = [TWO_LAB[0], dict(TWO_LAB[1], display_timezone="Asia/Singapore")]
    sel = _query(_db(utc_then_sg), "selection")[0]
    assert sel["time_zone"] == "Asia/Singapore" and sel["data_as_of"] == "2026-12-16 20:00 Asia/Singapore"
    assert sel["previous_run"] == "2026-12-16 11:58 Asia/Singapore · ff98fd"     # every label in the latest zone


def test_dsql_register_without_the_zone_column_still_works():
    db = _db(TWO_LAB, with_tz_column=False)
    assert _opts(db, "run_options", with_tz_column=False) == \
        ["2026-12-16 10:16 UTC · d82bce", "2026-12-16 03:58 UTC · ff98fd"]


def test_dsql_unfinished_run_is_selectable_and_marked_partial():
    rows = TWO_LAB + [_run("suite-r-run001", "LAB", "2026-12-16 11:00:05", None, status="RUNNING"),
                      _run("suite-x-aud001", "AUDIT", "2026-12-16 09:00:00", "2026-12-16 09:05:00")]
    res = [(TWO_LAB[1]["run_id"], "A-01", "clinician", 4, "Genie answers", "PASS", "ok", "2026-12-16 10:20:00"),
           (TWO_LAB[1]["run_id"], "P-01", "admin", 1, "Region", "PASS", "ok", "2026-12-16 10:20:00"),
           ("suite-r-run001", "P-01", "admin", 1, "Region", "PASS", "ok", "2026-12-16 11:01:00")]
    db = _db(rows, res, CAT)
    opts = _opts(db, "run_options")
    assert opts[0] == "2026-12-16 11:00 UTC · run001 (unfinished)" and len(opts) == 3
    assert _query(db, "selection")[0]["run_id"] == TWO_LAB[1]["run_id"]   # default: latest FINISHED run
    sel = _query(db, "selection", run=opts[0])[0]
    assert sel["run_id"] == "suite-r-run001" and sel["status"] == "RUNNING (unfinished: partial results)"
    assert not sel["run_finished"]
    got = {r["test_id"]: r for r in _query(db, "results", run=opts[0])}
    assert got["P-01"]["status"] == "PASS"                                 # recorded so far
    assert got["A-01"]["status"] == "MISSING"
    assert got["A-01"]["observed"] == "not recorded yet: this run is unfinished (partial results)"
    cmp = {c["test_id"]: c for c in _query(db, "compare", compare_run="LAB · " + opts[0])}
    assert cmp["A-01"]["change"] == "not recorded yet (unfinished run)" and cmp["P-01"]["change"] == "unchanged"
    head = _query(db, "compare_runs", compare_run="LAB · " + opts[0])
    assert head[1]["run_id"] == "suite-r-run001" and head[1]["status"] == "RUNNING (unfinished: partial results)"
    assert head[0]["run_id"] == TWO_LAB[1]["run_id"]                      # base: the finished LAB run before it
    hist = _query(db, "run_history")
    assert hist[0]["status"] == "RUNNING (unfinished: partial results)" and hist[0]["run_finished"] is None
    # a finished run's missing result keeps its own wording
    fin = {r["test_id"]: r for r in _query(_db(TWO_LAB, res[2:], CAT), "results")}
    assert fin["A-01"]["observed"].startswith("no result in this run")
    assert _opts(db, "run_options", mode="AUDIT") == ["2026-12-16 09:00 UTC · aud001"]


CMP_CAT = CAT + [("S-01", "clinician", 5, "Serving", "allowed", "demo", "persona"),
                 ("O-01", "admin", 7, "Audit log", "on", "audit", "audit")]
CMP_RUNS = [_run("suite-a-aud001", "AUDIT", "2026-12-15 09:00:00", "2026-12-15 09:05:00", tz="Asia/Singapore"),
            _run("suite-l-lab001", "LAB", "2026-12-16 03:00:00", "2026-12-16 03:20:00", tz="Asia/Singapore"),
            _run("suite-a-aud002", "AUDIT", "2026-12-16 06:00:00", "2026-12-16 06:05:00", tz="Asia/Singapore"),
            _run("suite-l-lab002", "LAB", "2026-12-16 10:16:37", "2026-12-16 10:35:11", tz="Asia/Singapore")]


def _res(run, test, persona, status):
    return (run, test, persona, 1, test, status, f"{status.lower()} in {run[-6:]}", "2026-12-16 11:00:00")


CMP_RES = [_res("suite-l-lab001", "A-01", "clinician", "PASS"), _res("suite-l-lab001", "P-01", "admin", "FAIL"),
           _res("suite-l-lab001", "S-01", "clinician", "PASS"),
           _res("suite-l-lab002", "A-01", "clinician", "FAIL"), _res("suite-l-lab002", "P-01", "admin", "PASS"),
           _res("suite-l-lab002", "S-01", "clinician", "SKIP"),
           _res("suite-a-aud001", "P-01", "admin", "PASS"), _res("suite-a-aud001", "O-01", "admin", "PASS"),
           _res("suite-a-aud002", "P-01", "admin", "PASS"), _res("suite-a-aud002", "O-01", "admin", "FAIL")]


def _cmp(db, **kw):
    return {(c["test_id"], c["persona"]): c for c in _query(db, "compare", **kw)}


def test_dsql_compare_options_are_every_run_of_both_modes_newest_first():
    opts = _opts(_db(CMP_RUNS), "compare_run_options")
    assert opts == ["LAB · 2026-12-16 18:16 Asia/Singapore · lab002",
                    "AUDIT · 2026-12-16 14:00 Asia/Singapore · aud002",
                    "LAB · 2026-12-16 11:00 Asia/Singapore · lab001",
                    "AUDIT · 2026-12-15 17:00 Asia/Singapore · aud001"]


def test_dsql_compare_defaults_latest_of_the_mode_and_the_run_before_it():
    db = _db(CMP_RUNS, CMP_RES, CMP_CAT)
    head = _query(db, "compare_runs")                                     # install has LAB runs: LAB
    assert [(h["role"], h["run_id"], h["chosen_by"]) for h in head] == \
        [("Base run", "suite-l-lab001", DEFAULT), ("Compare run", "suite-l-lab002", DEFAULT)]
    assert head[1]["mode"] == "LAB" and head[1]["pass"] == 1 and head[1]["fail"] == 1 and head[1]["skip"] == 1
    assert head[0]["note"] is None
    rows = _query(db, "compare")
    assert [(r["test_id"], r["change"]) for r in rows] == \
        [("A-01", "new FAIL"), ("P-01", "fixed"), ("S-01", "newly SKIP")]   # changes first
    assert rows[0]["base_observed"] == "pass in lab001" and rows[0]["compare_observed"] == "fail in lab002"
    audit = _query(db, "compare_runs", mode="AUDIT")                       # MODE sets the defaults
    assert [h["run_id"] for h in audit] == ["suite-a-aud001", "suite-a-aud002"]
    assert {k[0]: c["change"] for k, c in _cmp(db, mode="AUDIT").items()} == \
        {"O-01": "new FAIL", "P-01": "other change"}                        # PASS both, observation differs
    assert _query(db, "compare", compare_run="no such run")[0]["compare_status"] == "FAIL"   # unknown: default


def test_dsql_compare_two_picked_runs_of_different_modes():
    db = _db(CMP_RUNS, CMP_RES, CMP_CAT)
    opts = _opts(db, "compare_run_options")
    kw = dict(base_run=opts[3], compare_run=opts[2])                       # AUDIT aud001 -> LAB lab001
    head = _query(db, "compare_runs", **kw)
    assert [(h["mode"], h["run_id"], h["chosen_by"]) for h in head] == \
        [("AUDIT", "suite-a-aud001", PICKED), ("LAB", "suite-l-lab001", PICKED)]
    got = _cmp(db, **kw)
    assert got[("P-01", "admin")]["change"] == "new FAIL"
    assert got[("A-01", "clinician")]["change"] == "only in compare run"   # LAB-only test
    assert got[("A-01", "clinician")]["base_status"] is None
    assert got[("O-01", "admin")]["change"] == "only in base run"          # AUDIT-only test
    assert got[("O-01", "admin")]["compare_status"] is None
    # a picked base newer than the compare run, and only the base picked (compare: the default)
    assert [h["run_id"] for h in _query(db, "compare_runs", base_run=opts[1])] == ["suite-a-aud002", "suite-l-lab002"]


def test_dsql_compare_same_run_and_no_base_run_say_so():
    db = _db(CMP_RUNS, CMP_RES, CMP_CAT)
    lab2 = "LAB · 2026-12-16 18:16 Asia/Singapore · lab002"
    rows = _query(db, "compare", base_run=lab2, compare_run=lab2)
    assert [(r["test_id"], r["change"]) for r in rows] == [(None, "same run selected: Base run and Compare run are "
                                                                   "one run; pick two different runs")]
    head = _query(db, "compare_runs", base_run=lab2, compare_run=lab2)
    assert [h["run_id"] for h in head] == ["suite-l-lab002"] * 2 and head[0]["note"].startswith("same run selected")
    first = "LAB · 2026-12-16 11:00 Asia/Singapore · lab001"                # the first LAB run has no base
    assert [r["change"] for r in _query(db, "compare", compare_run=first)] == \
        ["no base run: no finished run of this mode before the compare run; pick a Base run"]
    head = _query(db, "compare_runs", compare_run=first)
    assert head[0]["run_id"] is None and head[0]["run"].startswith("no base run")
    assert head[1]["run_id"] == "suite-l-lab001"
    assert head[0]["status"] is None and head[0]["pass"] is None and head[1]["status"] == "SUCCESS"


def test_dsql_compare_same_status_other_observation_and_unfinished_missing():
    """Review of #26: equal status with a different observation is a change; a finished MISSING vs an unfinished
    run's MISSING is 'not recorded yet', not 'unchanged'."""
    rows = [_run("suite-l-lab001", "LAB", "2026-12-16 03:00:00", "2026-12-16 03:20:00"),
            _run("suite-l-lab002", "LAB", "2026-12-16 10:00:00", "2026-12-16 10:20:00"),
            _run("suite-l-run003", "LAB", "2026-12-16 11:00:00", None, status="RUNNING")]
    res = [("suite-l-lab001", "A-01", "clinician", 4, "Genie answers", "FAIL", "error A", "2026-12-16 03:10:00"),
           ("suite-l-lab002", "A-01", "clinician", 4, "Genie answers", "FAIL", "error B", "2026-12-16 10:10:00"),
           ("suite-l-lab001", "P-01", "admin", 1, "Region", "PASS", "ok", "2026-12-16 03:10:00"),
           ("suite-l-lab002", "P-01", "admin", 1, "Region", "PASS", "ok", "2026-12-16 10:10:00")]
    db = _db(rows, res, CAT)
    got = _query(db, "compare")                                            # default: lab001 -> lab002
    assert [(r["test_id"], r["change"], r["changed"]) for r in got] == \
        [("A-01", "other change", 1), ("P-01", "unchanged", 0)]            # changes first
    # base: a finished run without a result for S-01 (MISSING); compare: the unfinished run, nothing recorded yet
    cat = CAT + [("S-01", "clinician", 5, "Serving", "allowed", "demo", "persona")]
    unf = {r["test_id"]: r for r in _query(_db(rows, res, cat), "compare",
                                           compare_run="LAB · 2026-12-16 11:00 UTC · run003 (unfinished)")}
    assert (unf["S-01"]["base_status"], unf["S-01"]["compare_status"]) == ("MISSING", "MISSING")
    assert unf["S-01"]["change"] == "not recorded yet (unfinished run)" and unf["S-01"]["changed"] == 1


FAILED_EMPTY = "FAILED: no results recorded (the run failed before any test ran)"
FAILED_SOME = "FAILED: the run failed, its results may be incomplete"
# LAB: two SUCCESS runs, then one that FAILED before any job ran (no result rows: seen live, 7bf7ba after d82bce).
# AUDIT: an older register's run without a status (counts as successful), then a FAILED run with some results.
DEF_RUNS = [_run("suite-l-ff98fd", "LAB", "2026-12-16 03:58:32", "2026-12-16 04:18:58"),
            _run("suite-l-d82bce", "LAB", "2026-12-16 10:16:37", "2026-12-16 10:35:11"),
            _run("suite-l-7bf7ba", "LAB", "2026-12-17 01:00:00", "2026-12-17 01:01:00", status="FAILED", n_pass=0),
            _run("suite-a-aud001", "AUDIT", "2026-12-15 09:00:00", "2026-12-15 09:05:00", status=None),
            _run("suite-a-aud002", "AUDIT", "2026-12-16 09:00:00", "2026-12-16 09:02:00", status="FAILED")]
DEF_RES = [_res("suite-l-ff98fd", "A-01", "clinician", "PASS"), _res("suite-l-ff98fd", "P-01", "admin", "PASS"),
           _res("suite-l-d82bce", "A-01", "clinician", "FAIL"), _res("suite-l-d82bce", "P-01", "admin", "PASS"),
           _res("suite-a-aud001", "P-01", "admin", "PASS"), _res("suite-a-aud002", "P-01", "admin", "FAIL")]
FAILED_LAB = "2026-12-17 01:00 UTC · 7bf7ba"


def test_dsql_failed_latest_run_is_not_the_default_on_results_and_compare():
    db = _db(DEF_RUNS, DEF_RES, CAT)
    opts = _opts(db, "run_options")
    assert opts[0] == FAILED_LAB and len(opts) == 3                        # still listed, newest first
    sel = _query(db, "selection")[0]
    assert sel["run_id"] == "suite-l-d82bce" and sel["status"] == "SUCCESS"
    assert {r["suite_run_id"] for r in _query(db, "results")} == {"suite-l-d82bce"}
    head = _query(db, "compare_runs")
    assert [(h["run_id"], h["chosen_by"]) for h in head] == [("suite-l-ff98fd", DEFAULT),
                                                             ("suite-l-d82bce", DEFAULT)]
    assert [(r["test_id"], r["change"]) for r in _query(db, "compare")] == [("A-01", "new FAIL"),
                                                                             ("P-01", "other change")]
    assert {r["run"] for r in _query(db, "overview") if r["mode"] == "LAB"} == {"LAB · 2026-12-16 10:16 UTC · d82bce"}


def test_dsql_failed_run_picked_explicitly_shows_the_failed_marker():
    db = _db(DEF_RUNS, DEF_RES, CAT)
    sel = _query(db, "selection", run=FAILED_LAB)[0]
    assert sel["run_id"] == "suite-l-7bf7ba" and sel["status"] == FAILED_EMPTY and sel["run_finished"]
    assert {r["status"] for r in _query(db, "results", run=FAILED_LAB)} == {"MISSING"}
    head = _query(db, "compare_runs", compare_run="LAB · " + FAILED_LAB)
    assert [(h["run_id"], h["chosen_by"]) for h in head] == [("suite-l-d82bce", DEFAULT),
                                                             ("suite-l-7bf7ba", PICKED)]
    assert head[1]["status"] == FAILED_EMPTY and head[1]["missing"] == 2
    head = _query(db, "compare_runs", base_run="LAB · " + FAILED_LAB)       # picked as the base run too
    assert head[0]["run_id"] == "suite-l-7bf7ba" and head[0]["chosen_by"] == PICKED
    assert _query(db, "run_history")[0]["status"] == FAILED_EMPTY


def test_dsql_only_failed_runs_default_to_the_latest_failed():
    rows = [dict(r, status="FAILED") for r in DEF_RUNS if r["mode"] == "LAB"]
    db = _db(rows, DEF_RES, CAT)
    sel = _query(db, "selection")[0]
    assert sel["run_id"] == "suite-l-7bf7ba" and sel["status"] == FAILED_EMPTY
    assert [h["run_id"] for h in _query(db, "compare_runs")] == ["suite-l-d82bce", "suite-l-7bf7ba"]
    assert _query(db, "compare_runs")[0]["status"] == FAILED_SOME
    assert {r["run"] for r in _query(db, "overview")} == {"LAB · " + FAILED_LAB}


def test_dsql_default_successful_run_per_mode():
    db = _db(DEF_RUNS, DEF_RES, CAT)
    sel = _query(db, "selection", mode="AUDIT")[0]                         # NULL status (older register): successful
    assert sel["run_id"] == "suite-a-aud001" and sel["status"] == "FINISHED"
    picked = _query(db, "selection", mode="AUDIT", run="2026-12-16 09:00 UTC · aud002")[0]
    assert picked["run_id"] == "suite-a-aud002" and picked["status"] == FAILED_SOME
    audit = _query(db, "compare_runs", mode="AUDIT")
    assert [h["run_id"] for h in audit] == [None, "suite-a-aud001"]          # nothing before it: no base run
    assert {(r["mode"], r["run"]) for r in _query(db, "overview")} == \
        {("LAB", "LAB · 2026-12-16 10:16 UTC · d82bce"), ("AUDIT", "AUDIT · 2026-12-15 09:00 UTC · aud001")}
    # base default: the SUCCESS run before the compare run, skipping a FAILED one in between
    later = DEF_RUNS + [_run("suite-a-aud003", "AUDIT", "2026-12-17 09:00:00", "2026-12-17 09:05:00")]
    assert [h["run_id"] for h in _query(_db(later, DEF_RES, CAT), "compare_runs", mode="AUDIT")] == \
        ["suite-a-aud001", "suite-a-aud003"]


def test_dsql_pickers_list_their_default_option_first_and_it_selects_the_default_run():
    """Each run picker's first option is its explicit default (also the parameter's default, so no blank entry):
    it selects what an empty value (the runner's) selects, the default rule; a real label still selects exactly its
    run; no real label can equal a default option."""
    db = _db(CMP_RUNS, CMP_RES, CMP_CAT)
    # RUN (global): the default option, then every run of the mode
    lab = _opts(db, "run_options")
    assert lab == ["2026-12-16 18:16 Asia/Singapore · lab002", "2026-12-16 11:00 Asia/Singapore · lab001"]
    assert _opts(db, "run_options", mode="AUDIT") == ["2026-12-16 14:00 Asia/Singapore · aud002",
                                                      "2026-12-15 17:00 Asia/Singapore · aud001"]
    for name in ("selection", "results"):
        assert _query(db, name) == _query(db, name, run="") == _query(db, name, run=PARAM_DEFAULT["run"])
    assert _query(db, "selection")[0]["run_id"] == "suite-l-lab002"
    for label, rid in zip(lab, ("suite-l-lab002", "suite-l-lab001")):
        assert [s["run_id"] for s in _query(db, "selection", run=label)] == [rid]
        assert {r["suite_run_id"] for r in _query(db, "results", run=label)} == {rid}
    # BASE RUN / COMPARE RUN: the same runs after each picker's own default option
    cmp_opts = _opts(db, "compare_run_options")
    assert _opts(db, "base_run_options") == cmp_opts and len(cmp_opts) == 4
    blank = dict(base_run="", compare_run="")
    for name in ("compare_runs", "compare"):
        assert _query(db, name) == _query(db, name, **blank)
    assert [(h["run_id"], h["chosen_by"]) for h in _query(db, "compare_runs")] == \
        [("suite-l-lab001", DEFAULT), ("suite-l-lab002", DEFAULT)]
    rid = {o: "suite-" + ("l-" if o.startswith("LAB") else "a-") + o[-6:] for o in cmp_opts}
    for label in cmp_opts:
        head = _query(db, "compare_runs", compare_run=label)
        assert (head[1]["run_id"], head[1]["chosen_by"]) == (rid[label], PICKED)
        head = _query(db, "compare_runs", base_run=label)
        assert (head[0]["run_id"], head[0]["chosen_by"]) == (rid[label], PICKED)
    # one picker's default option means nothing to the other: unknown there, so its default applies too
    swapped = dict(base_run=PARAM_DEFAULT["compare_run"], compare_run=PARAM_DEFAULT["base_run"])
    assert _query(db, "compare_runs", **swapped) == _query(db, "compare_runs")
    defaults = {PARAM_DEFAULT[k] for k in ("run", "base_run", "compare_run")}
    assert len(defaults) == 3 and all(d.startswith("(Default) ") for d in defaults)
    assert not any(o.startswith("(") for o in lab + cmp_opts)          # a real label starts with a date or a mode
