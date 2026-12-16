"""The results dashboard's RUN filter, run selection, run history, Results and Compare, evaluated offline: the
generated dataset SQL runs on an in-memory SQLite database (the Spark functions it uses are registered as Python
functions). Regressions: every run of the selected mode is an option, newest first, an unfinished one too; every label
names exactly one run (two runs in the same second, a repeated DST hour) and selecting it shows that run; the empty
default is the latest finished run of the mode; times are shown in the latest run's display zone (UTC when it has
none); an unfinished run's results are marked partial.

What SQLite can't show, and how it is covered instead:
* Session time zones and Spark's own timestamp functions. Here `convert_timezone(..., timestampadd(MICROSECOND,
  unix_micros(x), ...))` is replaced by one Python function (UTC instant -> wall clock in the zone, zoneinfo DST
  rules); the expression itself is asserted textually, and its text is cut from string() (never date_format). That
  it is correct on Databricks under any session time zone (incl. DST gaps and overlaps) is checked live, read-only,
  by scripts/check_dashboard_live.py.
* QUALIFY, FULL OUTER JOIN (SQLite 3.31), IS DISTINCT FROM, left(): rewritten to equivalents (QUALIFY -> a filtered
  subquery; FULL -> LEFT, equal here because every fixture result is a catalogue test and compared runs share the
  catalogue). The rewrites are listed in _sqlite().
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
    args = {k: params.get(k, "") for k in ("mode", "run", "run_id") if ":" + k in sql}
    cur = db.execute(sql, args)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _run(run_id, mode, start, end, status="SUCCESS", tz=None, n_pass=1):
    return {"run_id": run_id, "mode": mode, "started_at": start, "finished_at": end, "status": status,
            "run_by": "u", "started_from": "shell", "n_pass": n_pass, "display_timezone": tz}


TWO_LAB = [_run("suite-20261216T035818Z-ff98fd", "LAB", "2026-12-16 03:58:32", "2026-12-16 04:18:58"),
           _run("suite-20261216T101633Z-d82bce", "LAB", "2026-12-16 10:16:37", "2026-12-16 10:35:11")]
CAT = [("A-01", "clinician", 4, "Genie answers", "allowed", "demo", "persona"),
       ("P-01", "admin", 1, "Region", "ap-southeast-1", "demo,audit", "audit")]


def test_dsql_two_runs_of_a_mode_are_both_run_options_newest_first():
    db = _db(TWO_LAB)
    opts = [o["run_label"] for o in _query(db, "run_options")]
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
    opts = [o["run_label"] for o in _query(db, "run_options")]
    assert opts == ["2026-12-16 18:16 Asia/Singapore · bbb222", "2026-12-16 18:16 Asia/Singapore · aaa111"]
    assert len(set(opts)) == 2
    for label, rid, status in ((opts[0], "suite-x-bbb222", "FAIL"), (opts[1], "suite-x-aaa111", "PASS")):
        assert [s["run_id"] for s in _query(db, "selection", run=label)] == [rid]
        got = {(r["test_id"], r["persona"]): r for r in _query(db, "results", run=label)}
        assert got[("A-01", "clinician")]["status"] == status and got[("A-01", "clinician")]["suite_run_id"] == rid
    cmp = _query(db, "compare", run=opts[0])                             # the later of the two vs the earlier
    assert [(c["test_id"], c["previous_status"], c["current_status"]) for c in cmp] == [("A-01", "PASS", "FAIL")]


def test_dsql_colliding_tags_use_the_whole_run_id():
    rows = [_run("suite-a-cafe01", "LAB", "2026-12-16 10:16:10", "2026-12-16 10:20:00"),
            _run("suite-b-cafe01", "LAB", "2026-12-16 10:16:50", "2026-12-16 10:21:00")]
    opts = [o["run_label"] for o in _query(_db(rows), "run_options")]
    assert opts == ["2026-12-16 10:16 UTC · suite-b-cafe01", "2026-12-16 10:16 UTC · suite-a-cafe01"]
    assert [s["run_id"] for s in _query(_db(rows), "selection", run=opts[1])] == ["suite-a-cafe01"]


def test_dsql_dst_gap_and_repeated_hour_in_the_display_zone():
    rows = [_run("suite-g-000001", "LAB", "2026-03-29 02:00:00", "2026-03-29 02:10:00", tz="Europe/Berlin"),
            _run("suite-o-000002", "LAB", "2026-10-25 00:30:00", "2026-10-25 00:40:00", tz="Europe/Berlin"),
            _run("suite-o-000003", "LAB", "2026-10-25 01:30:00", "2026-10-25 01:40:00", tz="Europe/Berlin")]
    db = _db(rows)
    opts = [o["run_label"] for o in _query(db, "run_options")]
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
    assert [o["run_label"] for o in _query(db, "run_options", with_tz_column=False)] == \
        ["2026-12-16 10:16 UTC · d82bce", "2026-12-16 03:58 UTC · ff98fd"]


def test_dsql_unfinished_run_is_selectable_and_marked_partial():
    rows = TWO_LAB + [_run("suite-r-run001", "LAB", "2026-12-16 11:00:05", None, status="RUNNING"),
                      _run("suite-x-aud001", "AUDIT", "2026-12-16 09:00:00", "2026-12-16 09:05:00")]
    res = [(TWO_LAB[1]["run_id"], "A-01", "clinician", 4, "Genie answers", "PASS", "ok", "2026-12-16 10:20:00"),
           (TWO_LAB[1]["run_id"], "P-01", "admin", 1, "Region", "PASS", "ok", "2026-12-16 10:20:00"),
           ("suite-r-run001", "P-01", "admin", 1, "Region", "PASS", "ok", "2026-12-16 11:01:00")]
    db = _db(rows, res, CAT)
    opts = [o["run_label"] for o in _query(db, "run_options")]
    assert opts[0] == "2026-12-16 11:00 UTC · run001 (unfinished)" and len(opts) == 3
    assert _query(db, "selection")[0]["run_id"] == TWO_LAB[1]["run_id"]   # default: latest FINISHED run
    sel = _query(db, "selection", run=opts[0])[0]
    assert sel["run_id"] == "suite-r-run001" and sel["status"] == "RUNNING (unfinished: partial results)"
    assert not sel["run_finished"]
    got = {r["test_id"]: r for r in _query(db, "results", run=opts[0])}
    assert got["P-01"]["status"] == "PASS"                                 # recorded so far
    assert got["A-01"]["status"] == "MISSING"
    assert got["A-01"]["observed"] == "not recorded yet: this run is unfinished (partial results)"
    cmp = {c["test_id"]: c for c in _query(db, "compare", run=opts[0])}
    assert cmp["A-01"]["change"] == "not recorded yet (run unfinished)" and "P-01" not in cmp
    hist = _query(db, "run_history")
    assert hist[0]["status"] == "RUNNING (unfinished: partial results)" and hist[0]["run_finished"] is None
    # a finished run's missing result keeps its own wording
    fin = {r["test_id"]: r for r in _query(_db(TWO_LAB, res[2:], CAT), "results")}
    assert fin["A-01"]["observed"].startswith("no result in this run")
    assert [o["run_label"] for o in _query(db, "run_options", mode="AUDIT")] == ["2026-12-16 09:00 UTC · aud001"]
