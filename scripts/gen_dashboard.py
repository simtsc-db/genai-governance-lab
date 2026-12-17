#!/usr/bin/env python3
"""Regenerate src/dashboards/results.lvdash.json: one results dashboard per install, over its run register.

Exactly two global filters, both dataset parameters (their defaults can't be static values):
  MODE  AUDIT | LAB. Empty (the default) = the install's own mode: LAB if the install has LAB runs, else AUDIT.
  RUN   any run of the selected mode: its start in the display time zone and its run ID's tag ('2026-12-13 16:27
        Asia/Singapore · 2a0197'; the whole run ID where two tags collide; ' (unfinished)' while it runs), newest
        first; every label names exactly one run and selects exactly that run. Its options come from a dataset the
        MODE parameter filters (they cascade), after its explicit default option RUN_DEFAULT (listed first, the
        parameter's default), which selects the default run of the selected mode (DEFAULT_RANK), as does an empty value
        (the runner's) or a label that isn't one run of the selected mode.
Default run (wherever no run is picked: RUN, the Compare page's defaults, the Overview): the latest SUCCESS run (or one
of an older register without a status), else the latest finished run of any status (FAILED), else the latest run. A
run that failed before recording anything must not hide the last good run. Every run stays listed and selectable; a
shown FAILED run says so in its status ('FAILED: no results recorded' when it has no result rows).
Times: stored in UTC (TIMESTAMP). The dashboard shows them in the display time zone: the display_timezone the runner
recorded with the LATEST run (the bundle variable; UTC when it was unusable or missing, which the runner then logs),
UTC when that run has none. Read schema-tolerantly (to_json(struct(*))), so a register without the column (before its
next run adds it) still works. Lakeview shows a TIMESTAMP as the warehouse session renders it (UTC unless the TIMEZONE
SQL setting says otherwise), not in the viewer's browser zone, hence the conversion in SQL (LOCAL: from the UTC
instant, independent of the session time zone, verified live by scripts/check_dashboard_live.py).
An unfinished run's results are partial: its status says so, and a test without a result yet reads "not recorded yet".
Freshness: Lakeview keeps a dashboard result cache for up to 24 hours that a new run doesn't invalidate. The selected
run's row says when its data was queried ('Data as of'); Refresh on the dashboard reruns every query.
The first dataset (`results`) is also what the runner reads (`./lab results`, the RUN notebook): with the extra
parameter `run_id` it selects one run by its ID.

The Compare page compares any two runs, either mode, with its own two filters BASE RUN and COMPARE RUN (page-level,
dataset parameters; labels: the mode and the RUN label, 'LAB · 2026-12-16 18:16 Asia/Singapore · d82bce'). The global
MODE filter sets their defaults (COMPARE RUN: the default run of the mode; BASE RUN: the default run among the
finished runs of the compare run's mode before it), each picker's first option (CMP_DEFAULTS); the global RUN filter
doesn't apply there. Rules: CMP_PICK below.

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
# One color per status on every chart, in this (legend) order: steps of the dataviz reference palette chosen so that
# neighbours stay apart (validate_palette.js, light and dark surface: every hard check passes; PASS/FAIL sit in the
# CVD 6-8 band, so the Run history chart adds a marker shape per status, a legend and tooltips, and its table repeats
# the counts).
STATUS_COLORS = [("PASS", "#008300"), ("FAIL", "#E34948"), ("SKIP", "#6250D6"), ("MANUAL", "#EB6834"),
                 ("INFO", "#2A78D6"), ("PENDING", "#EDA100"), ("MISSING", "#E87BA4")]
STATUS_SHAPES = ["circle", "cross", "square", "diamond", "triangle-up", "triangle-down", "triangle-right"]

# The display time zone: the display_timezone the LATEST run (any mode) recorded, UTC if it recorded none (an invalid
# value, a runner before this column, a register without the column: read without naming it). The runner's log says
# the same for the run it just started.
REG_TZ = "get_json_object(to_json(struct(*)), '$.display_timezone')"
# A stored TIMESTAMP (an instant) as wall-clock time in the display zone, independent of the warehouse session's time
# zone: its UTC wall clock is built from the epoch micros (TIMESTAMP_NTZ arithmetic: no session zone involved), then
# converted from UTC (convert_timezone applies the display zone's DST rules for that instant). TIMESTAMP_NTZ result.
LOCAL = ("convert_timezone('UTC', {tz}, timestampadd(MICROSECOND, unix_micros({col}), "
         "TIMESTAMP_NTZ'1970-01-01 00:00:00'))")
# Its text, cut from the TIMESTAMP_NTZ's string form: date_format would cast it back through the session time zone
# (a wall-clock time inside the session zone's DST gap comes out an hour later).
MINUTE = "substr(string({x}), 1, 16)"                                                  # 'yyyy-MM-dd HH:mm'
ISO = "concat(substr(string({x}), 1, 10), 'T', substr(string({x}), 12, 8))"            # 'yyyy-MM-ddTHH:mm:ss'
# A run's preference as the default run: 0 SUCCESS (NULL: an older register's finished run), 1 finished with another
# status (FAILED), 2 unfinished. default_rank 1 = the default run of its mode: the latest run of the lowest class.
DEFAULT_CLASS = "CASE WHEN finished AND coalesce(status, 'SUCCESS') = 'SUCCESS' THEN 0 WHEN finished THEN 1 ELSE 2 END"
# The run register, one row per run: the mode normalized (rows of earlier versions say audit / demo); the run's label:
# its start in the display zone to the minute, the zone, and the last 6 characters of its run ID (the whole ID where
# those collide), so every label names exactly one run; an unfinished run says so; its result rows; its default rank.
RUNS = f"""WITH reg AS (
  SELECT *, {REG_TZ} AS run_tz FROM suite_runs
), zone AS (
  SELECT coalesce((SELECT run_tz FROM reg ORDER BY started_at DESC, run_id DESC LIMIT 1), 'UTC') AS tz
), runs0 AS (
  SELECT r.run_id, r.started_at, r.finished_at, r.status, r.run_by, r.started_from, r.warehouse, r.git_commit,
         r.bundle_seq, r.n_pass, r.n_fail, r.n_skip, r.n_manual, r.n_info, r.n_pending, r.n_missing,
         CASE upper(r.mode) WHEN 'LAB' THEN 'LAB' WHEN 'DEMO' THEN 'LAB' ELSE 'AUDIT' END AS run_mode,
         z.tz AS display_tz,
         {LOCAL.format(tz="z.tz", col="r.started_at")} AS started_local,
         {LOCAL.format(tz="z.tz", col="r.finished_at")} AS finished_local,
         (r.status IS NULL OR (r.finished_at IS NOT NULL AND r.status <> 'RUNNING')) AS finished,
         coalesce(n.n, 0) AS n_results
  FROM reg r CROSS JOIN zone z
  LEFT JOIN (SELECT run_id, count(*) AS n FROM test_results GROUP BY run_id) n ON n.run_id = r.run_id
), runs1 AS (
  SELECT *, concat({MINUTE.format(x="started_local")}, ' ', display_tz) AS start_label,
         count(*) OVER (PARTITION BY {MINUTE.format(x="started_local")}, substr(run_id, -6)) AS same_tag
  FROM runs0
), runs AS (
  SELECT *, concat(start_label, ' · ', CASE WHEN same_tag > 1 THEN run_id ELSE substr(run_id, -6) END,
                   CASE WHEN finished THEN '' ELSE ' (unfinished)' END) AS run_label,
         {DEFAULT_CLASS} AS default_class,
         row_number() OVER (PARTITION BY run_mode ORDER BY {DEFAULT_CLASS}, started_at DESC, run_id DESC)
           AS default_rank
  FROM runs1
)"""
# The explicit default option of each run picker: listed first, the parameter's default, and selecting what an empty
# value selects (the default rule). A single-select parameter filter shows its parameter's value as its selection, so
# a default of '' showed as a blank entry. Each starts with '(', which no real label does (RUN: its start date; BASE /
# COMPARE RUN: its mode), and sorts before every digit and letter, so it stays first whatever order the dropdown uses.
RUN_DEFAULT = "(Default) latest successful run of this mode"
CMP_DEFAULTS = {"compare_run": "(Default) latest successful run", "base_run": "(Default) run before the Compare run"}
PARAM_DEFAULTS = {"run": RUN_DEFAULT, **CMP_DEFAULTS}


def picked(keyword: str) -> str:
    """SQL: the picker parameter `keyword` names a run (it is neither empty nor its default option)."""
    return f":{keyword} NOT IN ('', '{PARAM_DEFAULTS[keyword]}')"


def with_default(keyword: str, label: str, query: str) -> str:
    """A picker's options: its default option first, then the `label` column of `query` (which selects label,
    started_at, run_id) newest first."""
    return (f"SELECT {label} FROM (\n  SELECT '{PARAM_DEFAULTS[keyword]}' AS {label}, NULL AS started_at, "
            f"NULL AS run_id, 0 AS opt_ord\n  UNION ALL\n{query}\n) o\nORDER BY opt_ord, started_at DESC, run_id DESC")


# The selected mode and run (parameters :mode, :run and, for the runner, :run_id) and the previous run of that mode.
# Each priority matches at most one run: :run_id is the register's key, :run is resolved to a run ID only when exactly
# one run of the mode has that label (labels are unique by construction), else the default run of the mode.
PICK = """, pick AS (
  SELECT coalesce(nullif(:mode, ''), CASE WHEN max(CASE WHEN run_mode = 'LAB' THEN 1 END) = 1 THEN 'LAB'
                                          ELSE 'AUDIT' END) AS sel_mode
  FROM runs
), chosen AS (
  SELECT min(r.run_id) AS run_id, count(*) AS n FROM runs r CROSS JOIN pick p
  WHERE """ + picked("run") + """ AND r.run_label = :run AND r.run_mode = p.sel_mode
), cand AS (
  SELECT r.*, CASE WHEN :run_id <> '' AND r.run_id = :run_id THEN 0
                   WHEN c.n = 1 AND r.run_id = c.run_id THEN 1
                   WHEN r.default_rank = 1 AND r.run_mode = p.sel_mode THEN 2 END AS pri
  FROM runs r CROSS JOIN pick p CROSS JOIN chosen c
), sel AS (
  SELECT * FROM cand WHERE pri IS NOT NULL ORDER BY pri LIMIT 1
), prev AS (
  SELECT r.* FROM runs r JOIN sel s ON r.run_mode = s.run_mode AND r.finished
    AND (r.started_at < s.started_at OR (r.started_at = s.started_at AND r.run_id < s.run_id))
  ORDER BY r.started_at DESC, r.run_id DESC LIMIT 1
)"""
FAILED_EMPTY = "FAILED: no results recorded (the run failed before any test ran)"
FAILED_SOME = "FAILED: the run failed, its results may be incomplete"
# A run's status as shown: an unfinished run's results are partial (tests not run yet show as MISSING); a FAILED run
# says so prominently (it is never a default while a SUCCESS run of its mode exists, but it can be picked).
SHOWN_STATUS = ("CASE WHEN NOT {r}.finished "
                "THEN concat(coalesce({r}.status, 'RUNNING'), ' (unfinished: partial results)') "
                f"WHEN {{r}}.status = 'FAILED' AND {{r}}.n_results = 0 THEN '{FAILED_EMPTY}' "
                f"WHEN {{r}}.status = 'FAILED' THEN '{FAILED_SOME}' "
                "ELSE coalesce({r}.status, 'FINISHED') END")
UNFINISHED_NOTE = "not recorded yet: this run is unfinished (partial results)"


def results_for(run_cte: str, alias: str) -> str:
    """Per test and persona for the run in CTE `run_cte`: its latest result, or MISSING / PENDING where the
    catalogue expects one for the run's mode and there is none (for an unfinished run: not recorded yet)."""
    return f"""{alias}_expected AS (
  SELECT c.test_id, c.persona, c.layer, c.title, c.expected, c.source, s.finished AS run_finished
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
                                   WHEN NOT e.run_finished THEN '{UNFINISHED_NOTE}'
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
RUN_PARAMS = ("mode", "run", "run_id")
CMP_PARAMS = ("mode", "base_run", "compare_run")

SQL = {
    # what the runner reads too: one run's results (the selected one)
    "results": RUNS + PICK + ", " + results_for("sel", "res") + f"""
SELECT test_id, layer, {LAYER} AS layer_name, {FEATURE} AS feature, title, persona, status, expected, observed,
       doc_url, ts, (SELECT run_id FROM sel) AS suite_run_id, (SELECT run_mode FROM sel) AS suite_mode,
       (SELECT run_label FROM sel) AS run_label
FROM res""",
    # the selected run, one row (shown on the Results and Compare pages)
    "selection": RUNS + PICK + """
SELECT s.run_mode AS mode, s.run_label AS run, s.run_by, """ + SHOWN_STATUS.format(r="s") + """ AS status,
       (SELECT run_label FROM prev) AS previous_run, s.run_id, s.started_local AS run_start, s.display_tz AS time_zone,
       s.finished AS run_finished,
       concat(""" + MINUTE.format(x=LOCAL.format(tz="s.display_tz", col="current_timestamp()")) + """,
              ' ', s.display_tz) AS data_as_of
FROM sel s""",
    # options of the MODE filter
    "mode_options": RUNS + """
SELECT DISTINCT run_mode FROM runs ORDER BY run_mode""",
    # options of the RUN filter: its default option, then every run of the selected mode (an unfinished one too),
    # newest first (cascades from MODE). No finished condition, no limit.
    "run_options": RUNS + PICK + "\n" + with_default("run", "run_label", """\
  SELECT r.run_label, r.started_at, r.run_id, 1 AS opt_ord FROM runs r CROSS JOIN pick p
  WHERE r.run_mode = p.sel_mode"""),
    # Run history: every run of the selected mode with its counts and duration
    "run_history": RUNS + PICK + RUN_COUNTS + """
SELECT r.run_label AS run, r.run_mode AS mode, r.run_by, r.started_from,
       """ + SHOWN_STATUS.format(r="r") + """ AS status,
       r.started_at, r.started_local AS run_started, r.finished_local AS run_finished,
       """ + ISO.format(x="r.started_local") + """ AS started_iso, r.display_tz AS time_zone,
       round((unix_timestamp(r.finished_at) - unix_timestamp(r.started_at)) / 60.0, 1) AS duration_min,
""" + ",\n".join(f"       coalesce((SELECT sum(n) FROM run_counts c WHERE c.run_id = r.run_id AND c.status = '{st}'), 0) "
                 f"AS {st.lower()}" for st, _ in STATUS_COLORS) + """,
       r.warehouse, r.git_commit, r.bundle_seq, r.run_id
FROM runs r CROSS JOIN pick p WHERE r.run_mode = p.sel_mode
ORDER BY r.started_at DESC, r.run_id DESC""",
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

# Compare page: any two runs, picked by the page's own BASE RUN / COMPARE RUN filters (parameters :base_run,
# :compare_run; the global MODE filter only sets the defaults, the global RUN filter doesn't apply). A picker label is
# the run's mode and its RUN label ('LAB · 2026-12-16 18:16 Asia/Singapore · d82bce'), unique across both modes. A
# label selects its run only when exactly one run has it; otherwise (the default option, empty, unknown) the default
# applies:
#   compare run: the default run of the selected mode (DEFAULT_CLASS: SUCCESS first) if it is finished, else the
#                default run of the other mode if finished, else the latest run;
#   base run:    among the finished runs of the compare run's mode that started before it, the latest SUCCESS run,
#                else the latest one.
CMP_LABEL = """, labeled AS (
  SELECT *, concat(run_mode, ' · ', run_label) AS cmp_label FROM runs
)"""
CMP_PICK = CMP_LABEL + """, mode_default AS (
  SELECT coalesce(nullif(:mode, ''), CASE WHEN max(CASE WHEN run_mode = 'LAB' THEN 1 END) = 1 THEN 'LAB'
                                          ELSE 'AUDIT' END) AS sel_mode
  FROM runs
), picked AS (
  SELECT 'compare' AS role, min(run_id) AS run_id, count(*) AS n FROM labeled
  WHERE """ + picked("compare_run") + """ AND cmp_label = :compare_run
  UNION ALL
  SELECT 'base' AS role, min(run_id) AS run_id, count(*) AS n FROM labeled
  WHERE """ + picked("base_run") + """ AND cmp_label = :base_run
), crun AS (
  SELECT l.*, p.run_id IS NOT NULL AS was_picked FROM labeled l CROSS JOIN mode_default m
  LEFT JOIN picked p ON p.role = 'compare' AND p.n = 1 AND p.run_id = l.run_id
  ORDER BY CASE WHEN p.run_id IS NOT NULL THEN 0 WHEN l.finished AND l.run_mode = m.sel_mode THEN 1
                WHEN l.finished THEN 2 ELSE 3 END, l.default_class, l.started_at DESC, l.run_id DESC
  LIMIT 1
), brun AS (
  SELECT l.*, p.run_id IS NOT NULL AS was_picked FROM labeled l CROSS JOIN crun c
  LEFT JOIN picked p ON p.role = 'base' AND p.n = 1 AND p.run_id = l.run_id
  WHERE p.run_id IS NOT NULL OR (l.run_mode = c.run_mode AND l.finished
        AND (l.started_at < c.started_at OR (l.started_at = c.started_at AND l.run_id < c.run_id)))
  ORDER BY CASE WHEN p.run_id IS NOT NULL THEN 0 ELSE 1 END, l.default_class, l.started_at DESC, l.run_id DESC
  LIMIT 1
)"""
SAME_RUN = "same run selected: Base run and Compare run are one run; pick two different runs"
NO_BASE = "no base run: no finished run of this mode before the compare run; pick a Base run"
# Change categories, changes first (change_order). A missing result of an unfinished run is 'not recorded yet' whatever
# the other run has. 'unchanged' = the same status AND exactly the same observation text (compared verbatim, no
# normalisation): the same status with a different observation (FAIL 'error A' -> FAIL 'error B') is 'other change'.
CHANGES = ["new FAIL", "fixed", "newly SKIP", "only in base run", "only in compare run", "other change",
           "not recorded yet (unfinished run)", "unchanged"]
# The options of BASE RUN and of COMPARE RUN: its default option, then every run of both modes, newest first; one
# dataset per picker. A filter's selection filters every widget of its page on the dataset of its options field,
# except the filter itself; with one shared options dataset each picker's selection filtered the other picker's
# options to that label: no options.
CMP_PICKERS = (("cmp_base", "BASE RUN", "base_run"), ("cmp_compare", "COMPARE RUN", "compare_run"))
for _, _, kw in CMP_PICKERS:
    SQL[f"{kw}_options"] = RUNS + CMP_LABEL + "\n" + with_default(kw, "cmp_label", """\
  SELECT cmp_label, started_at, run_id, 1 AS opt_ord FROM labeled""")
PICKED_BY = {True: "you picked it", False: "default (no run picked)"}
SQL["compare_runs"] = RUNS + CMP_PICK + RUN_COUNTS + """, roles AS (
  SELECT 'Base run' AS role, 1 AS ord UNION ALL SELECT 'Compare run' AS role, 2 AS ord
), both_runs AS (
  SELECT 1 AS ord, * FROM brun UNION ALL SELECT 2 AS ord, * FROM crun
)
SELECT x.role, r.run_mode AS mode, coalesce(r.run_label, '""" + NO_BASE + """') AS run,
       CASE WHEN r.run_id IS NOT NULL THEN """ + SHOWN_STATUS.format(r="r") + """ END AS status, r.run_by,
       CASE WHEN r.run_id IS NULL THEN NULL WHEN r.was_picked THEN '""" + PICKED_BY[True] + """'
            ELSE '""" + PICKED_BY[False] + """' END AS chosen_by,
       CASE WHEN (SELECT run_id FROM brun) = (SELECT run_id FROM crun) THEN '""" + SAME_RUN + """' END AS note,
""" + ",\n".join(f"       CASE WHEN r.run_id IS NOT NULL THEN coalesce((SELECT sum(n) FROM run_counts c "
                 f"WHERE c.run_id = r.run_id AND c.status = '{st}'), 0) END AS {st.lower()}"
                 for st, _ in STATUS_COLORS) + """,
       r.run_id
FROM roles x LEFT JOIN both_runs r ON r.ord = x.ord
ORDER BY x.ord"""
SQL["compare"] = RUNS + CMP_PICK + ", " + results_for("brun", "b") + ", " + results_for("crun", "c") + """, k AS (
  SELECT test_id, persona FROM b UNION SELECT test_id, persona FROM c
), pair AS (
  SELECT k.test_id, k.persona, coalesce(c.title, b.title) AS title, b.status AS base_status,
         c.status AS compare_status, b.observed AS base_observed, c.observed AS compare_observed
  FROM k LEFT JOIN b ON b.test_id = k.test_id AND b.persona = k.persona
         LEFT JOIN c ON c.test_id = k.test_id AND c.persona = k.persona
), cls AS (
  SELECT p.*, CASE
           WHEN p.base_status IS NULL THEN 'only in compare run'
           WHEN p.compare_status IS NULL THEN 'only in base run'
           WHEN (NOT cr.finished AND p.compare_status = 'MISSING') OR (NOT br.finished AND p.base_status = 'MISSING')
             THEN 'not recorded yet (unfinished run)'
           WHEN p.compare_status = p.base_status AND coalesce(p.compare_observed, '') = coalesce(p.base_observed, '')
             THEN 'unchanged'
           WHEN p.compare_status = 'FAIL' AND p.base_status <> 'FAIL' THEN 'new FAIL'
           WHEN p.base_status = 'FAIL' AND p.compare_status = 'PASS' THEN 'fixed'
           WHEN p.compare_status = 'SKIP' AND p.base_status <> 'SKIP' THEN 'newly SKIP'
           ELSE 'other change' END AS change
  FROM pair p CROSS JOIN crun cr CROSS JOIN brun br
  WHERE br.run_id <> cr.run_id
)
SELECT test_id, persona, change, CASE change """ + " ".join(f"WHEN '{c}' THEN {i + 1}" for i, c in
                                                          enumerate(CHANGES)) + """ END AS change_order,
       change <> 'unchanged' AS changed, base_status, compare_status, title, base_observed, compare_observed
FROM cls
UNION ALL
SELECT NULL AS test_id, NULL AS persona,
       CASE WHEN (SELECT count(*) FROM brun) = 0 THEN '""" + NO_BASE + """' ELSE '""" + SAME_RUN + """' END AS change,
       0 AS change_order, NULL AS changed, NULL AS base_status, NULL AS compare_status, NULL AS title,
       NULL AS base_observed, NULL AS compare_observed
FROM (SELECT 1 AS one) d
WHERE (SELECT count(*) FROM brun) = 0 OR (SELECT run_id FROM brun) = (SELECT run_id FROM crun)
ORDER BY change_order, test_id, persona"""


def overview_sql() -> str:
    """The default run of each mode (DEFAULT_RANK), one row per mode and status, with the live count."""
    per = "\n  UNION ALL\n".join(f"  SELECT l.run_mode, l.run_label, l.run_by, l.run_id, '{st}' AS status FROM latest l"
                                 for st, _ in STATUS_COLORS)
    return RUNS + RUN_COUNTS + f""", latest AS (SELECT * FROM runs WHERE default_rank = 1),
statuses AS (
{per}
)
SELECT s.run_mode AS mode, concat(s.run_mode, ' · ', s.run_label) AS run, s.run_by, s.status,
       coalesce(c.n, 0) AS tests
FROM statuses s LEFT JOIN run_counts c ON c.run_id = s.run_id AND c.status = s.status"""


# Overview: the default AUDIT and LAB run side by side (not filtered: both modes, always the latest)
SQL["overview"] = overview_sql()


def lines(sql: str) -> list:
    return [ln + "\n" for ln in sql.strip().split("\n")]


def dataset(name: str, display: str, params=()) -> dict:
    d = {"name": name, "displayName": display, "queryLines": lines(SQL[name])}
    if params:
        d["parameters"] = [{"keyword": k, "displayName": k, "dataType": "STRING",
                            "defaultSelection": {"values": {"dataType": "STRING",
                                                            "values": [{"value": PARAM_DEFAULTS.get(k, "")}]}}}
                           for k in params]
    return d


DATASETS = [dataset("results", "Results of the selected run (MISSING / PENDING spelled out)", RUN_PARAMS),
            dataset("selection", "The selected run", RUN_PARAMS),
            dataset("mode_options", "Modes (MODE filter options)"),
            dataset("run_options", "Runs of the selected mode, newest first (RUN filter options)", RUN_PARAMS),
            dataset("overview", "Latest AUDIT and LAB run"),
            dataset("run_history", "Runs of the selected mode", RUN_PARAMS),
            *[dataset(f"{kw}_options", f"Every run, both modes, newest first ({title} options)")
              for _, title, kw in CMP_PICKERS],
            dataset("compare_runs", "Compare: the base run and the compare run", CMP_PARAMS),
            dataset("compare", "Compare: every test in either run, its status in each and the change", CMP_PARAMS),
            dataset("inventory_summary", "Configuration inventory of the selected run: one row per check", RUN_PARAMS),
            dataset("inventory_detail", "Configuration inventory of the selected run: every record", RUN_PARAMS)]


def param_datasets(keyword):
    """The datasets that take the parameter `keyword`."""
    return [d["name"] for d in DATASETS if any(p["keyword"] == keyword for p in d.get("parameters", ()))]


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
    """A filter on the dataset parameter `keyword` of every dataset that takes it; its options come from `opts_field`
    of `opts_ds`. On the Filters page it is global, on a canvas page it applies to that page only."""
    queries = [{"name": f"opts_{name}", "query": {"datasetName": opts_ds,
                                                  "fields": [{"name": opts_field, "expression": f"`{opts_field}`"}],
                                                  "disaggregated": False}}]
    enc = [{"fieldName": opts_field, "displayName": title, "queryName": f"opts_{name}"}]
    for ds in param_datasets(keyword):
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


SELECTED = [("mode", "Mode"), ("run", "Run"), ("status", "Status"), ("run_by", "Run by"),
            ("previous_run", "Previous run of this mode"),
            ("data_as_of", "Data as of (results can be cached up to 24 h: Refresh shows a newer run)")]


HISTORY_FIELDS = ["started_iso", "run"] + [st.lower() for st, _ in STATUS_COLORS]


def history_chart(pos):
    """Run history: one point per run of the selected mode at its start time (display time zone), one line per status
    with the tests in that status. Vega-Lite, for the marker per point (shape and color per status) and the tooltip.
    started_iso is the start in the display zone without an offset, so the browser draws it as it is (no shift)."""
    vl = {"$schema": "https://vega.github.io/schema/vega-lite/v6.json",
          "data": {"name": "databricks_query"},
          "width": "container", "height": "container",
          "config": {"autosize": {"type": "fit", "contains": "padding"}, "view": {"stroke": None},
                     "axis": {"gridOpacity": 0.4, "domain": False, "tickColor": "#c9c8c4"}},
          "transform": [{"fold": [st.lower() for st, _ in STATUS_COLORS], "as": ["key", "tests"]},
                        {"calculate": "upper(datum.key)", "as": "status"}],
          "encoding": {
              "x": {"field": "started_iso", "type": "temporal", "title": "Run start (display time zone)",
                    "axis": {"format": "%Y-%m-%d %H:%M", "labelAngle": 0, "labelOverlap": True}},
              "y": {"field": "tests", "type": "quantitative", "title": "Tests", "scale": {"zero": True}},
              "color": {"field": "status", "type": "nominal", "title": "Status",
                        "scale": {"domain": [st for st, _ in STATUS_COLORS], "range": [c for _, c in STATUS_COLORS]},
                        "legend": {"orient": "top", "direction": "horizontal"}}},
          "layer": [
              {"mark": {"type": "line", "strokeWidth": 2, "interpolate": "linear"}},
              {"mark": {"type": "point", "filled": True, "size": 80, "opacity": 1},
               "encoding": {"shape": {"field": "status", "type": "nominal",
                                      "scale": {"domain": [st for st, _ in STATUS_COLORS], "range": STATUS_SHAPES},
                                      "legend": None},
                            "tooltip": [{"field": "run", "title": "Run"}, {"field": "status", "title": "Status"},
                                        {"field": "tests", "title": "Tests", "type": "quantitative"}]}}]}
    return {"widget": {"name": "hist_trend",
                       "queries": [{"name": "main_query", "query": fields(*HISTORY_FIELDS, ds="run_history")}],
                       "spec": {"version": 1, "widgetType": "custom-vega-viz",
                                "jsonSpec": {"type": "vega-lite", "spec": json.dumps(vl, separators=(",", ":"))},
                                "encodings": {"fields": [{"fieldName": f} for f in HISTORY_FIELDS]},
                                "data": {"queryName": "main_query"},
                                "frame": {"showTitle": True, "title": "Tests per status, run by run (selected mode)"}}},
            "position": pos}


PAGES = [
    {"name": "overview", "displayName": "Overview", "pageType": "PAGE_TYPE_CANVAS", "layoutVersion": "GRID_V1",
     "layout": [
         text("ov_title", ["## GenAI governance lab: latest AUDIT and LAB run",
                           "AUDIT: the read-only workspace checks. LAB: the sandbox with personas and every test. "
                           "This page always shows the latest successful run of each mode (else its latest finished run; the "
                           "filters don't apply)."],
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
         history_chart({"x": 0, "y": 0, "width": 12, "height": 6}),
         table("hist_table", "run_history",
               [("run", "Run"), ("mode", "Mode"), ("run_by", "Run by"), ("started_from", "From"),
                ("status", "Status"), ("duration_min", "Minutes"), ("pass", "PASS"), ("fail", "FAIL"),
                ("skip", "SKIP"), ("manual", "MANUAL"), ("info", "INFO"), ("pending", "PENDING"),
                ("missing", "MISSING"), ("warehouse", "Warehouse"), ("git_commit", "Commit"),
                ("bundle_seq", "Deploy seq")],
               "Runs of the selected mode, newest first", {"x": 0, "y": 6, "width": 12, "height": 7})]},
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
         *[{**param_filter(name, title, kw, f"{kw}_options", "cmp_label"),
            "position": {"x": 4 * i, "y": 0, "width": 4, "height": 2}}
           for i, (name, title, kw) in enumerate(CMP_PICKERS)],
         page_filter("cmp_change", "Change", "change", ("compare",), {"x": 8, "y": 0, "width": 4, "height": 2}),
         text("cmp_note", ["Any two runs, either mode. COMPARE RUN's default: the latest successful run of the MODE "
                           "filter's mode. BASE RUN's default: the successful run of the compare run's mode before it "
                           "(else a finished one; FAILED runs stay selectable). "
                           "The RUN filter doesn't apply on this page.\n", "\n",
                           "Change: **unchanged** = the same status and exactly the same observation; **other change** "
                           "= the status changed in a way not listed (e.g. PASS <-> MISSING, SKIP -> PASS), or the same "
                           "status with a different observation."], {"x": 0, "y": 2, "width": 12, "height": 2}),
         table("cmp_runs", "compare_runs",
               [("role", "Role"), ("mode", "Mode"), ("run", "Run"), ("status", "Status"), ("run_by", "Run by"),
                ("chosen_by", "Chosen"), ("pass", "PASS"), ("fail", "FAIL"), ("skip", "SKIP"),
                ("manual", "MANUAL"), ("info", "INFO"), ("pending", "PENDING"), ("missing", "MISSING"),
                ("note", "Note")], "Base run and compare run", {"x": 0, "y": 4, "width": 12, "height": 3}),
         table("cmp_table", "compare",
               [("test_id", "Test"), ("persona", "Persona"), ("change", "Change"), ("base_status", "Base"),
                ("compare_status", "Compare"), ("title", "Title"), ("base_observed", "Observed (base)"),
                ("compare_observed", "Observed (compare)")],
               "Every test in either run, changes first", {"x": 0, "y": 7, "width": 12, "height": 10})]},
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
