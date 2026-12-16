"""The results dashboard's RUN filter, run selection and run history, evaluated offline: the generated dataset SQL
runs on an in-memory SQLite register (the few Spark functions it uses are registered as Python functions). Regression
for "with 2 runs, the RUN filter offers only the older one": every run of the selected mode is an option, newest
first, an unfinished one too; the empty default is the latest finished run of the mode; times are shown in the
recorded display time zone (UTC when no run recorded one, or the register predates the column)."""
import datetime as dt
import json
import os
import re
import sqlite3
import zoneinfo

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
DASH = json.load(open(os.path.join(REPO, "src", "dashboards", "results.lvdash.json")))
REG_TZ = "get_json_object(to_json(struct(*)), '$.display_timezone')"
COLS = ("run_id, mode, started_at, finished_at, status, run_by, started_from, warehouse, git_commit, bundle_seq, "
        "n_pass, n_fail, n_skip, n_manual, n_info, n_pending, n_missing")
FMT = {"yyyy-MM-dd HH:mm": "%Y-%m-%d %H:%M", "yyyy-MM-dd HH:mm:ss": "%Y-%m-%d %H:%M:%S",
       "yyyy-MM-dd'T'HH:mm:ss": "%Y-%m-%dT%H:%M:%S"}


def _ts(v):
    return dt.datetime.fromisoformat(v) if v else None


def _shift(v, tz, to_utc):
    """Spark's from_utc_timestamp / to_utc_timestamp on a session-zone wall clock (the session here is UTC)."""
    t = _ts(v)
    if t is None:
        return None
    z = zoneinfo.ZoneInfo(tz)
    if to_utc:
        out = t.replace(tzinfo=z).astimezone(dt.timezone.utc).replace(tzinfo=None)
    else:
        out = t.replace(tzinfo=dt.timezone.utc).astimezone(z).replace(tzinfo=None)
    return out.isoformat(sep=" ")


def _db(rows, with_tz_column=True):
    db = sqlite3.connect(":memory:")
    db.create_function("current_timezone", 0, lambda: "Etc/UTC")
    db.create_function("to_utc_timestamp", 2, lambda v, tz: _shift(v, tz, True))
    db.create_function("from_utc_timestamp", 2, lambda v, tz: _shift(v, tz, False))
    db.create_function("date_format", 2, lambda v, f: _ts(v).strftime(FMT[f]) if v else None)
    db.create_function("concat", -1, lambda *a: None if any(x is None for x in a) else "".join(map(str, a)))
    db.create_function("now_ts", 0, lambda: "2026-12-16 12:00:00")
    db.create_function("unix_timestamp", 1, lambda v: _ts(v).replace(tzinfo=dt.timezone.utc).timestamp() if v else None)
    db.create_function("split", 2, lambda v, sep: json.dumps((v or "").split(sep)))
    db.create_function("array_contains", 2, lambda arr, x: int(x in json.loads(arr)))
    db.execute("CREATE TABLE test_catalogue (test_id, persona, layer, title, expected, modes, source)")
    db.execute("CREATE TABLE test_results (run_id, test_id, persona, status, ts)")
    cols = COLS + (", display_timezone" if with_tz_column else "")
    db.execute(f"CREATE TABLE suite_runs ({cols})")
    for r in rows:
        vals = [r.get(c.strip()) for c in cols.split(",")]
        db.execute(f"INSERT INTO suite_runs VALUES ({','.join('?' * len(vals))})", vals)
    return db


def _query(db, name, with_tz_column=True, **params):
    sql = "".join(next(d for d in DASH["datasets"] if d["name"] == name)["queryLines"])
    assert REG_TZ in sql                     # read without naming the column (an earlier register lacks it)
    sql = sql.replace(REG_TZ, "display_timezone" if with_tz_column else "NULL")
    sql = sql.replace("current_timestamp()", "now_ts()")
    sql = re.sub(r'"(yyyy[^"]*)"', lambda m: "'" + m.group(1).replace("'", "''") + "'", sql)   # Spark "..." literal
    sql = re.sub(r"FROM test_results\n\s*QUALIFY (row_number\(\) OVER \([^)]*\)) = 1",       # no QUALIFY in SQLite
                 r"FROM (SELECT *, \1 AS rn_ FROM test_results) WHERE rn_ = 1", sql)
    # SQLite 3.31 has no FULL OUTER JOIN; the result tables are empty here (counts are not under test), so LEFT is equal
    sql = sql.replace("FULL OUTER JOIN", "LEFT JOIN")
    args = {k: params.get(k, "") for k in ("mode", "run", "run_id") if ":" + k in sql}
    cur = db.execute(sql, args)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _run(run_id, mode, start, end, status="SUCCESS", tz=None, n_pass=1):
    return {"run_id": run_id, "mode": mode, "started_at": start, "finished_at": end, "status": status,
            "run_by": "u", "started_from": "shell", "n_pass": n_pass, "display_timezone": tz}


TWO_LAB = [_run("suite-a", "LAB", "2026-12-16 03:58:32", "2026-12-16 04:18:58", n_pass=70),
           _run("suite-b", "LAB", "2026-12-16 10:16:37", "2026-12-16 10:35:11", n_pass=71)]


def test_dsql_two_runs_of_a_mode_are_both_run_options_newest_first():
    db = _db(TWO_LAB)
    opts = _query(db, "run_options")
    assert [o["run_label"] for o in opts] == ["2026-12-16 10:16 UTC", "2026-12-16 03:58 UTC"]
    sel = _query(db, "selection")[0]                                       # empty default: the latest
    assert (sel["run_id"], sel["run"], sel["previous_run"]) == ("suite-b", "2026-12-16 10:16 UTC",
                                                                 "2026-12-16 03:58 UTC")
    older = _query(db, "selection", run="2026-12-16 03:58 UTC")[0]        # the older one is selectable
    assert older["run_id"] == "suite-a" and older["previous_run"] is None
    hist = _query(db, "run_history")
    assert [h["run_id"] for h in hist] == ["suite-b", "suite-a"]          # one row per run, newest first
    assert [h["started_iso"] for h in hist] == ["2026-12-16T10:16:37", "2026-12-16T03:58:32"]


def test_dsql_register_without_the_zone_column_still_works():
    db = _db(TWO_LAB, with_tz_column=False)
    assert [o["run_label"] for o in _query(db, "run_options", with_tz_column=False)] == \
        ["2026-12-16 10:16 UTC", "2026-12-16 03:58 UTC"]


def test_dsql_display_zone_unfinished_runs_and_modes():
    rows = TWO_LAB + [
        _run("suite-c", "LAB", "2026-12-16 11:00:05", None, status="RUNNING", tz="Asia/Singapore"),
        _run("suite-d", "LAB", "2026-12-16 10:16:59", "2026-12-16 10:40:00", tz="Asia/Singapore"),  # same minute as b
        _run("suite-x", "AUDIT", "2026-12-16 09:00:00", "2026-12-16 09:05:00")]
    db = _db(rows)
    opts = [o["run_label"] for o in _query(db, "run_options")]           # every LAB run, newest first
    assert opts == ["2026-12-16 19:00 Asia/Singapore (unfinished)", "2026-12-16 18:16:59 Asia/Singapore",
                    "2026-12-16 18:16:37 Asia/Singapore", "2026-12-16 11:58 Asia/Singapore"]
    assert _query(db, "selection")[0]["run_id"] == "suite-d"              # default: latest FINISHED run
    assert _query(db, "selection", run=opts[0])[0]["run_id"] == "suite-c"   # an unfinished run is selectable
    assert _query(db, "selection", run="2026-12-16 10:16 UTC")[0]["run_id"] == "suite-d"   # stale label: latest
    sel = _query(db, "selection")[0]
    assert sel["time_zone"] == "Asia/Singapore" and sel["data_as_of"] == "2026-12-16 20:00 Asia/Singapore"
    assert [o["run_label"] for o in _query(db, "run_options", mode="AUDIT")] == ["2026-12-16 17:00 Asia/Singapore"]
    hist = _query(db, "run_history")
    assert len(hist) == 4 and hist[0]["run_started"] == "2026-12-16 19:00:05" and hist[0]["run_finished"] is None
    assert {h["mode"] for h in _query(db, "run_history", mode="AUDIT")} == {"AUDIT"}
