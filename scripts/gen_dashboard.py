#!/usr/bin/env python3
"""Regenerate src/dashboards/results.lvdash.json: one results dashboard per install, over its run register.

Exactly two global filters, both dataset parameters (their defaults can't be static values):
  MODE  AUDIT | LAB. Empty (the default) = the install's own mode: LAB if the install has LAB runs, else AUDIT.
  RUN   a run of the selected mode, shown only as its start time ('2026-12-13 08:27 UTC'), newest first; its options
        come from a dataset the MODE parameter filters (they cascade). Empty (the default) = the latest finished run
        of the selected mode. A run that isn't of the selected mode also falls back to that latest run.
The first dataset (`results`) is also what the runner reads (`./lab results`, the RUN notebook): with the extra
parameter `run_id` it selects one run by its ID.

The Inventory page shows the configuration inventory of the selected run (src/lib/inventory.py): one summary row per
check (test_results) and its records (test_results_detail), filterable by category on the page itself.

Usage: python3 scripts/gen_dashboard.py           (rewrite after changing this script)
       python3 scripts/gen_dashboard.py --check   (read-only: exit 1 if the file is out of date)
"""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
OUT = os.path.join(ROOT, "src", "dashboards", "results.lvdash.json")
STATUS_COLORS = [("PASS", "#00A972"), ("FAIL", "#FF3621"), ("SKIP", "#919191"), ("MANUAL", "#FFAB00"),
                 ("INFO", "#2272B4"), ("PENDING", "#8E7CC3"), ("MISSING", "#1B3139")]

# The run register, one row per run: the mode normalized (rows of earlier versions say audit / demo), the start time
# in UTC as the run's label (seconds only where two runs of a mode start in the same minute), finished runs ranked.
RUNS = """WITH runs0 AS (
  SELECT run_id, started_at, finished_at, status, run_by, started_from, warehouse, git_commit, bundle_seq,
         n_pass, n_fail, n_skip, n_manual, n_info, n_pending, n_missing,
         CASE upper(mode) WHEN 'LAB' THEN 'LAB' WHEN 'DEMO' THEN 'LAB' ELSE 'AUDIT' END AS run_mode,
         to_utc_timestamp(started_at, current_timezone()) AS started_utc,
         to_utc_timestamp(finished_at, current_timezone()) AS finished_utc,
         (status IS NULL OR (finished_at IS NOT NULL AND status <> 'RUNNING')) AS finished
  FROM suite_runs
), runs1 AS (
  SELECT *, count(*) OVER (PARTITION BY run_mode, date_format(started_utc, 'yyyy-MM-dd HH:mm')) AS same_minute
  FROM runs0
), runs AS (
  SELECT *, concat(date_format(started_utc, CASE WHEN same_minute > 1 THEN 'yyyy-MM-dd HH:mm:ss'
                                                 ELSE 'yyyy-MM-dd HH:mm' END), ' UTC') AS run_label,
         CASE WHEN finished THEN row_number() OVER (PARTITION BY run_mode, finished ORDER BY started_at DESC) END
           AS finished_rank
  FROM runs1
)"""
# The selected mode and run (parameters :mode, :run and, for the runner, :run_id) and the previous run of that mode.
PICK = """, pick AS (
  SELECT coalesce(nullif(:mode, ''), CASE WHEN max(CASE WHEN run_mode = 'LAB' THEN 1 END) = 1 THEN 'LAB'
                                          ELSE 'AUDIT' END) AS sel_mode
  FROM runs
), cand AS (
  SELECT r.*, CASE WHEN :run_id <> '' AND r.run_id = :run_id THEN 0
                   WHEN :run <> '' AND r.run_label = :run AND r.run_mode = p.sel_mode AND r.finished THEN 1
                   WHEN r.finished_rank = 1 AND r.run_mode = p.sel_mode THEN 2 END AS pri
  FROM runs r CROSS JOIN pick p
), sel AS (
  SELECT * FROM cand WHERE pri IS NOT NULL ORDER BY pri LIMIT 1
), prev AS (
  SELECT r.* FROM runs r JOIN sel s ON r.run_mode = s.run_mode AND r.finished AND r.started_at < s.started_at
  ORDER BY r.started_at DESC LIMIT 1
)"""


def results_for(run_cte: str, alias: str) -> str:
    """Per test and persona for the run in CTE `run_cte`: its latest result, or MISSING / PENDING where the
    catalogue expects one for the run's mode and there is none."""
    return f"""{alias}_expected AS (
  SELECT c.test_id, c.persona, c.layer, c.title, c.expected, c.source
  FROM test_catalogue c CROSS JOIN {run_cte} s
  WHERE array_contains(split(c.modes, ','), CASE s.run_mode WHEN 'LAB' THEN 'demo' ELSE 'audit' END)
), {alias}_got AS (
  SELECT r.* FROM test_results r JOIN {run_cte} s ON r.run_id = s.run_id
  QUALIFY row_number() OVER (PARTITION BY r.test_id, r.persona ORDER BY r.ts DESC) = 1
), {alias} AS (
  SELECT coalesce(g.test_id, e.test_id) AS test_id, coalesce(g.persona, e.persona) AS persona,
         coalesce(g.layer, e.layer) AS layer, coalesce(g.title, e.title) AS title,
         coalesce(g.expected, e.expected) AS expected,
         coalesce(g.status, CASE WHEN e.source = 'evidence' THEN 'PENDING' ELSE 'MISSING' END) AS status,
         coalesce(g.observed, CASE WHEN e.source = 'evidence'
                                   THEN 'evidence job not run for this run yet (lab_evidence, next day)'
                                   ELSE 'no result in this run (job not run, or it failed before recording)' END)
           AS observed,
         g.doc_url, g.ts
  FROM {alias}_expected e FULL OUTER JOIN {alias}_got g ON e.test_id = g.test_id AND e.persona = g.persona
)"""


# Live counts per run and status (MISSING / PENDING included): what the dashboard shows. The register's n_* columns
# are the snapshot taken when the run ended; the scheduled evidence run fills PENDING results later.
RUN_COUNTS = """, rc_expected AS (
  SELECT r.run_id, c.test_id, c.persona, c.source
  FROM runs r JOIN test_catalogue c
    ON array_contains(split(c.modes, ','), CASE r.run_mode WHEN 'LAB' THEN 'demo' ELSE 'audit' END)
), rc_got AS (
  SELECT run_id, test_id, persona, status FROM test_results
  QUALIFY row_number() OVER (PARTITION BY run_id, test_id, persona ORDER BY ts DESC) = 1
), rc AS (
  SELECT coalesce(g.run_id, e.run_id) AS run_id,
         coalesce(g.status, CASE WHEN e.source = 'evidence' THEN 'PENDING' ELSE 'MISSING' END) AS status
  FROM rc_expected e FULL OUTER JOIN rc_got g
    ON e.run_id = g.run_id AND e.test_id = g.test_id AND e.persona = g.persona
), run_counts AS (
  SELECT run_id, status, count(*) AS n FROM rc GROUP BY run_id, status
)"""

LAYER = ("CASE layer WHEN 1 THEN '1 Platform' WHEN 2 THEN '2 Data' WHEN 3 THEN '3 Models & Gateway' "
         "WHEN 4 THEN '4 Genie' WHEN 5 THEN '5 Agents, MCP & Search' WHEN 6 THEN '6 Cost' WHEN 7 THEN '7 Audit' "
         "ELSE 'other' END")
FEATURE = ("CASE WHEN test_id IN ('D-06','D-07') THEN 'AI Functions' "
           "WHEN test_id IN ('B-13','B-14','B-15','B-16','B-17','B-18') THEN 'ML models' ELSE CASE left(test_id, 1) "
           "WHEN 'A' THEN 'Genie' WHEN 'D' THEN 'Unity Catalog data' WHEN 'F' THEN 'AI Functions' "
           "WHEN 'G' THEN 'Unity Gateway' WHEN 'B' THEN 'Who can build AI services' WHEN 'V' THEN 'Vector Search' "
           "WHEN 'T' THEN 'MCP & agent tools' WHEN 'S' THEN 'Model serving & agents' WHEN 'X' THEN 'MLflow traces' "
           "WHEN 'R' THEN 'Agent Bricks' WHEN 'P' THEN 'Platform' WHEN 'C' THEN 'Cost' WHEN 'O' THEN 'Audit' "
           "ELSE 'other' END END")
COUNTS = ("n_pass, n_fail, n_skip, n_manual, n_info, n_pending, n_missing")
PARAMS = [{"keyword": k, "displayName": k, "dataType": "STRING",
           "defaultSelection": {"values": {"dataType": "STRING", "values": [{"value": ""}]}}}
          for k in ("mode", "run", "run_id")]

SQL = {
    # what the runner reads too: one run's results (the selected one)
    "results": RUNS + PICK + ", " + results_for("sel", "res") + f"""
SELECT test_id, layer, {LAYER} AS layer_name, {FEATURE} AS feature, title, persona, status, expected, observed,
       doc_url, ts, (SELECT run_id FROM sel) AS suite_run_id, (SELECT run_mode FROM sel) AS suite_mode,
       (SELECT run_label FROM sel) AS run_label
FROM res""",
    # the selected run, one row (shown on the Results and Compare pages)
    "selection": RUNS + PICK + """
SELECT s.run_mode AS mode, s.run_label AS run, s.run_by, coalesce(s.status, 'FINISHED') AS status,
       (SELECT run_label FROM prev) AS previous_run, s.run_id
FROM sel s""",
    # options of the MODE filter
    "mode_options": RUNS + """
SELECT DISTINCT run_mode FROM runs ORDER BY run_mode""",
    # options of the RUN filter: finished runs of the selected mode, newest first (cascades from MODE)
    "run_options": RUNS + PICK + """
SELECT r.run_label, r.started_at FROM runs r CROSS JOIN pick p
WHERE r.run_mode = p.sel_mode AND r.finished ORDER BY r.started_at DESC""",
    # Run history: every run of the selected mode with its counts and duration
    "run_history": RUNS + PICK + RUN_COUNTS + """
SELECT r.run_label AS run, r.run_mode AS mode, r.run_by, r.started_from, coalesce(r.status, 'FINISHED') AS status,
       r.started_at, round((unix_timestamp(r.finished_at) - unix_timestamp(r.started_at)) / 60.0, 1) AS duration_min,
""" + ",\n".join(f"       coalesce((SELECT sum(n) FROM run_counts c WHERE c.run_id = r.run_id AND c.status = '{st}'), 0) "
                 f"AS {st.lower()}" for st, _ in STATUS_COLORS) + """,
       r.warehouse, r.git_commit, r.bundle_seq, r.run_id
FROM runs r CROSS JOIN pick p WHERE r.run_mode = p.sel_mode
ORDER BY r.started_at DESC""",
    # Compare: the selected run vs the previous run of the same mode, the tests whose status changed
    "compare": RUNS + PICK + ", " + results_for("sel", "cur") + ", " + results_for("prev", "old") + """
SELECT coalesce(c.test_id, o.test_id) AS test_id, coalesce(c.persona, o.persona) AS persona,
       coalesce(c.title, o.title) AS title, o.status AS previous_status, c.status AS current_status,
       CASE WHEN o.status IS NULL THEN 'new' WHEN c.status IS NULL THEN 'gone'
            WHEN c.status = 'PASS' THEN 'now PASS' WHEN o.status = 'PASS' THEN 'no longer PASS' ELSE 'changed' END
         AS change, c.observed
FROM cur c FULL OUTER JOIN old o ON c.test_id = o.test_id AND c.persona = o.persona
WHERE (SELECT count(*) FROM prev) = 1 AND (c.status IS DISTINCT FROM o.status)
ORDER BY test_id, persona""",
}


# Configuration inventory of the selected run: the summary rows (title '<area> (inventory)') and their records
INVENTORY = "(title LIKE '% (inventory)')"
SQL["inventory_summary"] = RUNS + PICK + f"""
SELECT r.test_id, {FEATURE.replace('test_id', 'r.test_id')} AS category, r.title, r.status, r.observed,
       CAST(get_json_object(r.evidence, '$.records') AS INT) AS records,
       get_json_object(r.evidence, '$.states') AS collection_states,
       get_json_object(r.evidence, '$.truncated') AS truncated,
       get_json_object(r.evidence, '$.collected_by') AS collected_by, r.ts
FROM test_results r JOIN sel s ON r.run_id = s.run_id
WHERE {INVENTORY.replace('title', 'r.title')}
QUALIFY row_number() OVER (PARTITION BY r.test_id ORDER BY r.ts DESC) = 1
ORDER BY r.test_id"""
SQL["inventory_detail"] = RUNS + PICK + f"""
SELECT d.test_id, {FEATURE.replace('test_id', 'd.test_id')} AS category, d.seq, d.scope, d.object_type,
       d.object_id, d.api, d.key, d.explicit_value, d.effective_value, d.inheritance, d.collection_state,
       d.attributes, d.collected_by, d.ts
FROM test_results_detail d JOIN sel s ON d.run_id = s.run_id
ORDER BY d.test_id, d.seq"""


def overview_sql() -> str:
    """The latest finished run of each mode, one row per mode and status, with the live count."""
    per = "\n  UNION ALL\n".join(f"  SELECT l.run_mode, l.run_label, l.run_by, l.run_id, '{st}' AS status FROM latest l"
                                 for st, _ in STATUS_COLORS)
    return RUNS + RUN_COUNTS + f""", latest AS (SELECT * FROM runs WHERE finished_rank = 1),
statuses AS (
{per}
)
SELECT s.run_mode AS mode, concat(s.run_mode, ' · ', s.run_label) AS run, s.run_by, s.status,
       coalesce(c.n, 0) AS tests
FROM statuses s LEFT JOIN run_counts c ON c.run_id = s.run_id AND c.status = s.status"""


# Overview: the latest finished AUDIT and LAB run side by side (not filtered: both modes, always the latest)
SQL["overview"] = overview_sql()


def lines(sql: str) -> list:
    return [ln + "\n" for ln in sql.strip().split("\n")]


def dataset(name: str, display: str, params: bool) -> dict:
    d = {"name": name, "displayName": display, "queryLines": lines(SQL[name])}
    if params:
        d["parameters"] = [dict(p) for p in PARAMS]
    return d


PARAM_DATASETS = ("results", "selection", "run_options", "run_history", "compare", "inventory_summary",
                  "inventory_detail")
DATASETS = [dataset("results", "Results of the selected run (MISSING / PENDING spelled out)", True),
            dataset("selection", "The selected run", True),
            dataset("mode_options", "Modes (MODE filter options)", False),
            dataset("run_options", "Finished runs of the selected mode (RUN filter options)", True),
            dataset("overview", "Latest AUDIT and LAB run", False),
            dataset("run_history", "Runs of the selected mode", True),
            dataset("compare", "Selected run vs the previous run of the same mode", True),
            dataset("inventory_summary", "Configuration inventory of the selected run: one row per check", True),
            dataset("inventory_detail", "Configuration inventory of the selected run: every record", True)]


def fields(*names, ds) -> dict:
    return {"datasetName": ds, "fields": [{"name": n, "expression": f"`{n}`"} for n in names], "disaggregated": True}


def table(name, ds, cols, title, pos):
    return {"widget": {"name": name, "queries": [{"name": "main_query", "query": fields(*[c for c, _ in cols], ds=ds)}],
                       "spec": {"version": 2, "widgetType": "table",
                                "encodings": {"columns": [{"fieldName": c, "displayName": t} for c, t in cols]},
                                "frame": {"showTitle": True, "title": title}}}, "position": pos}


def text(name, md, pos):
    return {"widget": {"name": name, "multilineTextboxSpec": {"lines": md}}, "position": pos}


def status_scale():
    return {"type": "categorical", "mappings": [{"value": v, "color": c} for v, c in STATUS_COLORS]}


def param_filter(name, title, keyword, opts_ds, opts_field):
    """A global filter on the dataset parameter `keyword` of every parameterized dataset; its options come from
    `opts_field` of `opts_ds`."""
    queries = [{"name": f"opts_{name}", "query": {"datasetName": opts_ds,
                                                  "fields": [{"name": opts_field, "expression": f"`{opts_field}`"}],
                                                  "disaggregated": False}}]
    enc = [{"fieldName": opts_field, "displayName": title, "queryName": f"opts_{name}"}]
    for ds in PARAM_DATASETS:
        queries.append({"name": f"p_{name}_{ds}", "query": {"datasetName": ds,
                                                             "parameters": [{"name": keyword, "keyword": keyword}],
                                                             "disaggregated": False}})
        enc.append({"parameterName": keyword, "queryName": f"p_{name}_{ds}"})
    return {"widget": {"name": f"filter_{name}", "queries": queries,
                       "spec": {"version": 2, "widgetType": "filter-single-select", "encodings": {"fields": enc},
                                "frame": {"showTitle": True, "title": title}}}}


def page_filter(name, title, field, datasets, pos):
    """A filter on this page only (a field of each dataset in `datasets`), not a global filter."""
    queries = [{"name": f"{name}_{ds}", "query": {"datasetName": ds, "fields": [{"name": field,
                                                                               "expression": f"`{field}`"}],
                                                   "disaggregated": False}} for ds in datasets]
    enc = [{"fieldName": field, "displayName": title, "queryName": f"{name}_{ds}"} for ds in datasets]
    return {"widget": {"name": name, "queries": queries,
                       "spec": {"version": 2, "widgetType": "filter-multi-select", "encodings": {"fields": enc},
                                "frame": {"showTitle": True, "title": title}}}, "position": pos}


SELECTED = [("mode", "Mode"), ("run", "Run (UTC)"), ("run_by", "Run by"), ("status", "Status"),
            ("previous_run", "Previous run of this mode")]
PAGES = [
    {"name": "overview", "displayName": "Overview", "pageType": "PAGE_TYPE_CANVAS", "layoutVersion": "GRID_V1",
     "layout": [
         text("ov_title", ["## GenAI governance lab: latest AUDIT and LAB run",
                           "AUDIT: the read-only workspace checks. LAB: the sandbox with personas and every test. "
                           "This page always shows the latest finished run of each mode (the filters don't apply)."],
              {"x": 0, "y": 0, "width": 12, "height": 2}),
         {"widget": {"name": "ov_bar", "queries": [{"name": "main_query", "query": {
             "datasetName": "overview",
             "fields": [{"name": "status", "expression": "`status`"}, {"name": "run", "expression": "`run`"},
                        {"name": "sum(tests)", "expression": "SUM(`tests`)"}], "disaggregated": False}}],
             "spec": {"version": 3, "widgetType": "bar", "encodings": {
                 "x": {"fieldName": "status", "scale": {"type": "categorical"}, "displayName": "Status"},
                 "y": {"fieldName": "sum(tests)", "scale": {"type": "quantitative"}, "displayName": "Tests"},
                 "color": {"fieldName": "run", "scale": {"type": "categorical"}, "displayName": "Run"}},
                 "mark": {"layout": "group"},
                 "frame": {"showTitle": True, "title": "Tests by status: latest AUDIT vs latest LAB"}}},
          "position": {"x": 0, "y": 2, "width": 7, "height": 6}},
         table("ov_table", "overview", [("run", "Run"), ("run_by", "Run by"), ("status", "Status"),
                                        ("tests", "Tests")], "Latest run per mode", {"x": 7, "y": 2, "width": 5,
                                                                                     "height": 6})]},
    {"name": "history", "displayName": "Run history", "pageType": "PAGE_TYPE_CANVAS", "layoutVersion": "GRID_V1",
     "layout": [
         {"widget": {"name": "hist_trend", "queries": [{"name": "main_query", "query": {
             "datasetName": "run_history",
             "fields": [{"name": "started_at", "expression": "`started_at`"},
                        {"name": "sum(pass)", "expression": "SUM(`pass`)"},
                        {"name": "sum(fail)", "expression": "SUM(`fail`)"}], "disaggregated": False}}],
             "spec": {"version": 3, "widgetType": "line", "encodings": {
                 "x": {"fieldName": "started_at", "scale": {"type": "temporal"}, "displayName": "Run start"},
                 "y": {"fields": [{"fieldName": "sum(pass)", "displayName": "PASS"},
                                  {"fieldName": "sum(fail)", "displayName": "FAIL"}],
                       "scale": {"type": "quantitative"}}},
                 "frame": {"showTitle": True, "title": "PASS and FAIL per run (selected mode)"}}},
          "position": {"x": 0, "y": 0, "width": 12, "height": 5}},
         table("hist_table", "run_history",
               [("run", "Run (UTC)"), ("mode", "Mode"), ("run_by", "Run by"), ("started_from", "From"),
                ("status", "Status"), ("duration_min", "Minutes"), ("pass", "PASS"), ("fail", "FAIL"),
                ("skip", "SKIP"), ("manual", "MANUAL"), ("info", "INFO"), ("pending", "PENDING"),
                ("missing", "MISSING"), ("warehouse", "Warehouse"), ("git_commit", "Commit"),
                ("bundle_seq", "Deploy seq")],
               "Runs of the selected mode, newest first", {"x": 0, "y": 5, "width": 12, "height": 7})]},
    {"name": "results", "displayName": "Results", "pageType": "PAGE_TYPE_CANVAS", "layoutVersion": "GRID_V1",
     "layout": [
         table("res_sel", "selection", SELECTED, "Selected run", {"x": 0, "y": 0, "width": 12, "height": 2}),
         {"widget": {"name": "res_bar", "queries": [{"name": "main_query", "query": {
             "datasetName": "results",
             "fields": [{"name": "status", "expression": "`status`"},
                        {"name": "count(test_id)", "expression": "COUNT(`test_id`)"}], "disaggregated": False}}],
             "spec": {"version": 3, "widgetType": "bar", "encodings": {
                 "x": {"fieldName": "status", "scale": {"type": "categorical"}, "displayName": "Status"},
                 "y": {"fieldName": "count(test_id)", "scale": {"type": "quantitative"}, "displayName": "Tests"},
                 "color": {"fieldName": "status", "scale": status_scale(), "displayName": "Status"}},
                 "frame": {"showTitle": True, "title": "Tests by status"}}},
          "position": {"x": 0, "y": 2, "width": 12, "height": 4}},
         table("res_table", "results",
               [("test_id", "Test"), ("status", "Status"), ("layer_name", "Layer"), ("persona", "Persona"),
                ("feature", "Feature"), ("title", "Title"), ("expected", "Expected"), ("observed", "Observed"),
                ("doc_url", "Docs")], "Results of the selected run, test by test", {"x": 0, "y": 6, "width": 12,
                                                                                   "height": 9})]},
    {"name": "compare", "displayName": "Compare", "pageType": "PAGE_TYPE_CANVAS", "layoutVersion": "GRID_V1",
     "layout": [
         table("cmp_sel", "selection", SELECTED, "Selected run and the previous run of the same mode",
               {"x": 0, "y": 0, "width": 12, "height": 2}),
         table("cmp_table", "compare",
               [("test_id", "Test"), ("persona", "Persona"), ("change", "Change"), ("previous_status", "Previous"),
                ("current_status", "Selected"), ("title", "Title"), ("observed", "Observed now")],
               "Tests whose status changed (empty: none changed, or no previous run of this mode)",
               {"x": 0, "y": 2, "width": 12, "height": 9})]},
    {"name": "inventory", "displayName": "Inventory", "pageType": "PAGE_TYPE_CANVAS", "layoutVersion": "GRID_V1",
     "layout": [
         table("inv_sel", "selection", SELECTED, "Selected run", {"x": 0, "y": 0, "width": 12, "height": 2}),
         text("inv_note", ["What is configured, recorded without a verdict (INFO). Account items need "
                           "`./lab run --account-profile <profile>`; otherwise they are not_collected. Users appear "
                           "only as their type."], {"x": 0, "y": 2, "width": 8, "height": 2}),
         page_filter("inv_category", "Category", "category", ("inventory_summary", "inventory_detail"),
                     {"x": 8, "y": 2, "width": 4, "height": 2}),
         table("inv_summary", "inventory_summary",
               [("test_id", "Check"), ("category", "Category"), ("title", "Area"), ("records", "Records"),
                ("collection_states", "Collection states"), ("truncated", "Truncated"),
                ("collected_by", "Collected by"), ("observed", "Summary")],
               "Inventory checks of the selected run", {"x": 0, "y": 4, "width": 12, "height": 6}),
         table("inv_detail", "inventory_detail",
               [("test_id", "Check"), ("category", "Category"), ("scope", "Scope"), ("object_type", "Object type"),
                ("object_id", "Object"), ("api", "API"), ("key", "Key"), ("explicit_value", "Explicit value"),
                ("effective_value", "Effective value"), ("inheritance", "Inheritance"),
                ("collection_state", "Collection state"), ("attributes", "Attributes"),
                ("collected_by", "Collected by")],
               "Inventory records of the selected run", {"x": 0, "y": 10, "width": 12, "height": 12})]},
    {"name": "filters", "displayName": "Filters", "pageType": "PAGE_TYPE_GLOBAL_FILTERS", "layoutVersion": "GRID_V1",
     "layout": [
         {**param_filter("mode", "MODE", "mode", "mode_options", "run_mode"),
          "position": {"x": 0, "y": 0, "width": 2, "height": 2}},
         {**param_filter("run", "RUN", "run", "run_options", "run_label"),
          "position": {"x": 0, "y": 2, "width": 2, "height": 2}}]},
]


def dashboard() -> dict:
    return {"datasets": DATASETS, "pages": PAGES}


def render() -> str:
    return json.dumps(dashboard(), indent=1) + "\n"


if __name__ == "__main__":
    text_now = render()
    if "--check" in sys.argv[1:]:
        cur = open(OUT).read() if os.path.exists(OUT) else ""
        if cur != text_now:
            print(f"{os.path.relpath(OUT, ROOT)} is out of date: run python3 scripts/gen_dashboard.py")
            sys.exit(1)
        print(f"{os.path.relpath(OUT, ROOT)} is up to date ({len(DATASETS)} datasets, {len(PAGES)} pages)")
        sys.exit(0)
    with open(OUT, "w") as f:
        f.write(text_now)
    print(f"wrote {os.path.relpath(OUT, ROOT)}")
