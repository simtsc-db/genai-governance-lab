# Install, run and uninstall: shell or Git folder

The GenAI governance lab installs from **either** a shell or a workspace **Git folder** and then runs with the same
commands. Both paths call the same runner (`src/lib/runner.py`), so the checks, the safety rules and the results are
identical.

| | Shell | Git folder |
|---|---|---|
| install | `./lab install audit` or `./lab install lab` (preview, confirm, bundle validate + deploy) | bundle panel > target `audit` or `lab` > **Deploy** |
| what would happen | `./lab preflight` | `RUN` notebook: the detect and preflight cells |
| run | `./lab run` (asks before it changes anything) | `RUN` notebook, **Run all** (the run cell runs only what the preflight cell showed, never after STOP rows) |
| results | `./lab results` (also writes `evidence/results-<target>-<suite>.csv`); one run: `./lab results --run <tag>` | `RUN` notebook: the results cell |
| evidence now (`lab`) | `./lab evidence` | `EVIDENCE` notebook, Run all |
| uninstall | `./lab uninstall` (plan, then asks); `./lab uninstall --plan` | `UNINSTALL` notebook: Run all with the `confirm` widget at `false` (default) shows the plan; set `confirm` to `true` to remove, then back to `false` |

```
install (deploy: schema, jobs, model service; no identities) -> run: preflight -> [lab: personas] -> setup ->
persona tests -> collect -> audit -> results -> [lab: evidence run ~24 h later] ... -> uninstall
```

## The two targets
* **`audit`**: a read-only check of an existing workspace. Deploys the results schema `<prefix>_genai_audit` (no
  grants), the job `<prefix>_audit` and the results dashboard. No personas, no sandbox data, no model service, no
  grants or ACLs.
* **`lab`**: the sandbox (schemas `<prefix>_genai_lab` and `<prefix>_genai_lab_tools`, synthetic data, UC policies,
  Genie Agent, model service `<prefix>_chat`, persona jobs) and every test, including the audit checks against the
  sandbox.

Each target always runs its own suite; there is no mode setting. The workspace comes from your CLI profile (shell) or
from the Git folder; it is never written into the repository. Both targets can be installed side by side.

## Settings
| Setting | Where | Meaning |
|---|---|---|
| `catalog` | `./lab install` asks (`--catalog`); Git folder: `databricks.yml` default, before Deploy | existing catalog; you need `CREATE SCHEMA` and `MANAGE` on it |
| `prefix` | same (`--prefix`) | 2-16 lowercase letters/digits; names everything the lab creates (default `lab`) |
| SQL warehouse | `./lab install`: a numbered list (`--warehouse <ID or exact name>` or `--create-warehouse`); Git folder: one include line in `databricks.yml` | **A** an existing warehouse, or **B** a dedicated lab warehouse `<prefix>_genai_<target>_wh` (serverless, 2X-Small, 1 cluster, auto-stop 10 min) that the bundle creates and uninstall deletes. Never picked for you. Jobs and dashboard use it through `${var.warehouse_id}` |
| `account_id` | `lab` only: `./lab install` (`--account-id`); Git folder: inferred, else one notebook widget | account UUID (Account console > your profile menu); shell: blank = the CLI profile's, if it has one |

Nothing else is needed. The shell keeps the settings in the untracked `.databricks/lab/<target>.json`. The Git-folder
notebooks have **no** target, catalog, prefix, warehouse, action or confirm setting; see
[The Git-folder notebooks](#the-git-folder-notebooks).
Advanced variables (`display_timezone`, `expected_region`, `approved_builders`, `cleartext_groups`, `expected_policy`,
tag keys, models) are in `databricks.yml` with working defaults. `display_timezone` (default `Asia/Singapore`) is the
time zone the results dashboard shows times in: an IANA ID such as `Europe/Berlin` or `America/New_York`, or `UTC`.
Change its `default:` in `databricks.yml` (shell and Git folder), then Deploy again; the next run records it.

**Optional endpoints are discovered**; preflight shows what it found, or the SKIP reason:
* V-01, V-02: only an ONLINE vector search endpoint tagged `lab_synthetic=true` (the lab creates its own index there
  and adds `CAN_USE` for its groups, both recorded and removed by uninstall); an untagged endpoint, or one Agent Bricks
  manages for a Knowledge Assistant or supervisor, is never touched;
* S-01: only a READY serving endpoint tagged `lab_synthetic=true` (the lab adds a `CAN_QUERY` entry on it; an
  untagged endpoint is never touched);
* R-01: the first Knowledge Assistant endpoint (configuration read only).

## Before you start: confirm with your identity and platform teams
The lab creates three service principals and four account groups, gives them access, and deletes them at the end.
This applies to the `lab` target only (the `audit` target creates no identity). Agree on the following first;
preflight checks items 4 and 5 and lists the rest as a *manual step*.

1. **Who provisions identities into the Databricks account?** Account-level SCIM from your identity provider
   (for example Entra ID or Okta), automatic identity management, or workspace-level SCIM.
2. **Will the IdP connector, Terraform or any clean-up job leave alone service principals and groups it didn't
   create?** Settings such as "remove unmanaged identities" or drift deletion would delete the lab's personas in
   the middle of a run, or recreate what teardown removed.
3. **May workspace admins create account service principals and groups in this workspace?** If policy says no,
   use the **pre-provisioned path**: an account admin (or your IdP) creates the personas, and the runner only
   assigns and grants (`manual_app_ids` / `manual_groups`, [below](#personas)).
4. **Will the person running the lab be a workspace admin?** Without it every identity step returns 403.
   *(preflight checks the `admins` group)*
5. **What is the workspace's `restrict_workspace_admins` setting, and is there a naming convention or a reserved
   prefix for groups?** The lab works under `RESTRICT_TOKENS_AND_JOB_RUN_AS`, because it grants you the Service
   Principal User role on each persona before it sets `run_as`. Pick a **distinctive `prefix`** so the lab's
   groups can't clash with groups your IdP pushes. *(preflight reads the setting when it can)*
6. **Are lab identities allowed in this account at all, or only in a sandbox workspace, and what should teardown
   remove?** Uninstall removes only identities the lab created and recorded (see [Uninstall](#uninstall)).
7. **Who can delete the persona service principals afterwards?** A workspace admin can create them, but on some
   accounts only an **account admin** can delete an account service principal (seen live: the delete is refused even
   for service principals the same admin created). Then uninstall removes everything else, takes the service
   principals' workspace access away and lists them for an account admin ([below](#uninstall)). To avoid that step,
   run the lab as an account admin, or have an account admin (or your IdP) pre-create the personas and use the
   manual fallback (`manual_app_ids` / `manual_groups`, [Personas](#personas)): uninstall never deletes provided
   identities.

## Prerequisites
* A **workspace admin** runs the lab (checklist item 4), with `CREATE SCHEMA` and `MANAGE` on the catalog.
* A **SQL warehouse** you choose (serverless recommended), or, for choice B, permission to create one (workspace
  admin or the `allow-cluster-create` entitlement) with serverless SQL enabled; preflight (and `./lab install`) stop
  with that reason and suggest an existing warehouse otherwise. Serverless notebooks and jobs; for the Git-folder
  path, Git folders.
* Shell path: the Databricks CLI, signed in (`databricks auth login -p <profile>`), and Python 3.10+. If the Python
  found doesn't have exactly the versions pinned in `src/constraints.txt`, `./lab` installs them into
  `.databricks/lab/venv` (once) and uses that.
* `lab` only: a catalog in which **only you and the catalog's owner** can write (MODIFY / MANAGE / ALL PRIVILEGES,
  directly or inherited). The owner counts only if its name resolves unambiguously, in workspace and account SCIM,
  to exactly one user or one service principal and **no group** has that name; a group, an ambiguous or an
  unresolvable owner is refused even when it holds no explicit grant (an owner can always write). The lab
  keeps its manifest and identity receipts in its schema, so preflight stops in a catalog others can write. The
  `audit` target has no such records and works in any catalog.
* `lab` only: you can manage the permissions of the warehouse (workspace admin, or `CAN_MANAGE` on it), because the
  personas need `CAN_USE` on it. Preflight stops otherwise.

**Upgrading from the previous version.** Deployments made with the earlier targets (`demo`, `customer`,
`customer_audit`, `workspace`), scripts (`scripts/run_demo.sh`, `scripts/teardown.sh`, ...) or the `00_run_lab`
notebook must be removed **with that version** (check out the commit that created them and run its teardown) before
you install this one. This version uses other names and records, doesn't recognise those deployments, and never
deletes what it can't prove it created.
* `lab` only: the account ID, and for the evidence run `SELECT` on `system.access.audit` and
  `system.ai_gateway.usage`.

**Effects of Enforce Unity Gateway** (Settings > Advanced). When it is on, `databricks-*` pay-per-token endpoints
are disabled, so a vector index with managed embeddings, an agent endpoint that calls one, and `ai_query` on a
`databricks-*` endpoint name stop working: V-01, V-02, S-01 and F-02 then **SKIP** with that reason
([configuration notes](configuration-notes.md#classic-serving-and-enforce-unity-gateway)), and
new classic external-model endpoints can't be created (B-05). Preflight shows the setting.

**Guardrail (M-04).** G-02 passes only once a service policy that blocks the NRIC prompt is attached to the lab's
model service `<prefix>_chat` and its name is in the `expected_policy` variable
([manual-steps.md M-04](manual-steps.md)). Until then G-02 is MANUAL; the run is not blocked.

**Customer-managed groups (IdP caveat).** If your IdP owns group membership (checklist items 1 and 2), the groups the
lab creates may be changed or removed by the next sync. Use the pre-provisioned path with groups your IdP manages,
or exclude the lab's `prefix` from the sync.

## Install
**Shell.** `./lab install lab -p <profile>` (or `audit`). It asks for the settings (or takes `--catalog`, `--prefix`,
`--account-id`; `--yes` for no questions) and for the SQL warehouse: a numbered list of the warehouses your profile
can see (name, type serverless/pro/classic, size, state), headed by *Create a dedicated lab warehouse (serverless,
2X-Small, auto-stop 10 min)*. Non-interactive, pass exactly one of `--warehouse <ID or exact name>` (checked against
that list) or `--create-warehouse`; without either it stops and prints the list. The choice is saved with the
settings and written to the untracked `.databricks/lab/warehouse/choice.yml` (a copy of `warehouse/existing.yml` or
`warehouse/lab_created.yml`), which `databricks.yml` includes. It prints a preview of what the deploy creates (target, workspace, user, catalog and schemas, every job, the model
service, the files, the dashboard, and the SQL warehouse: EXISTING (never changed) or CREATE) and asks for
confirmation (non-interactive: `--yes` is required). Only then does it save the
settings and run `databricks bundle validate --strict` and `databricks bundle deploy` for that target. Run it again to
redeploy (for example after pulling a new version); a redeploy through `./lab install` re-seals the deployment's
inventory (see [Uninstall](#uninstall)). After a Git-folder redeploy, the next `run` shows *re-seal* in its preflight
and re-seals only once you confirm.

**Shell or Git folder: one warehouse choice per checkout.** `./lab install` keeps its warehouse choice in the
untracked `.databricks/lab/warehouse/choice.yml`; the Git folder keeps it in `databricks.yml` (an uncommented
`- warehouse/...` include line). The two never mix: `./lab install` stops before asking anything if `databricks.yml`
enables a choice line, and preflight stops if both are active. To switch a checkout from the Git-folder workflow to
the shell, comment the include line out again; to switch from the shell to the Git-folder workflow, delete
`.databricks/lab/warehouse/choice.yml` (a Git folder never contains it: it is untracked). Uninstall first if the
target is installed: a deployment is removed by the workflow's own runner either way, but its warehouse choice is
fixed at deploy time.

**Git folder.** Workspace > your user folder > **Create > Git folder**, paste the repository URL, check out the branch
(your Git credentials need read access: Settings > Linked accounts). Edit the `catalog` / `prefix` defaults in
`databricks.yml` and choose the SQL warehouse: in its `include` list uncomment exactly one line,
`- warehouse/existing.yml` (then set your warehouse's ID on the `default:` line in `warehouse/existing.yml`) or
`- warehouse/lab_created.yml` (the bundle creates the dedicated lab warehouse). Open the bundle panel (the **Deployments** / bundle icon), pick target `audit` or
`lab` and click **Deploy**.

Deploying references **no identity**: the personas don't exist yet. Jobs have no `run_as`, schemas no grants, the
model service no grants or rate limit; the runner applies all of these at run time. A redeploy resets them (and the
evidence schedule); the next `run` applies them again.

## The Git-folder notebooks
Three notebooks at the top of the Git folder, each a column of cells run top to bottom (**Run all** is safe in each):

| notebook | cells | Run all does |
|---|---|---|
| `RUN` | setup → detect → preflight → run → results | the normal thing: detect, preflight, then the run only if preflight had no STOP rows, then the results. It runs the install's own mode: LAB on a lab install, AUDIT on an audit install |
| `RUN_AUDIT` | as `RUN` | lab install only: an AUDIT run (only the read-only workspace checks, no personas) into the same tables and dashboard; on an audit install it stops and says to use `RUN` |
| `UNINSTALL` | confirm widget → setup → detect → plan → uninstall | shows the plan; the uninstall cell prints it again and removes nothing while the `confirm` widget is `false` (its default) |
| `EVIDENCE` | setup → detect → check → evidence | `lab` only, the next day, if the scheduled evidence run didn't happen: runs it for the suite the check cell showed |

**No settings to fill in.** The detect cell finds your deployment of this bundle: the bundle folder Deploy writes,
`/Workspace/Users/<you>/.bundle/genai-governance-lab/<target>`. From its bundle state (`state/resources.json` or
`state/terraform.tfstate`) and the deployed `<prefix>_audit` job it reads the target, the catalog and prefix (the lab
schema `<catalog>.<prefix>_genai_<target>`, which the job's own parameters must repeat) and the SQL warehouse (the
job's `warehouse_id`; the lab's own warehouse if the bundle state has one), and prints them. Then:
* **nothing deployed**: it stops with *Deploy first*.
* **one target deployed**: it uses that one.
* **both targets deployed**: the only case with a target setting: a `target` dropdown appears, set to `none`, and the
  notebook stops until you choose `audit` or `lab` there and run it again.
* **`databricks.yml` doesn't match the deployment** (catalog, prefix, or the warehouse choice: the include line, and
  for `warehouse/existing.yml` its ID): RUN and EVIDENCE stop and list every difference; Deploy again from this Git
  folder (or undo the edit). UNINSTALL says so and removes the deployment as it was deployed.
* **an inconsistent deployment** (for example its audit job is gone after an interrupted uninstall): RUN and EVIDENCE
  stop; UNINSTALL removes what is left.
* **one deployment root only**: every cell is bound to the detected bundle folder (the shell: to the one `./lab
  install` recorded, else your default bundle folder). A deployment, job, checkpoint or bundle folder belonging to any
  other root (for example another user's deployment with the same catalog and prefix) is never used or removed: the
  notebook or command stops for manual review.
* **`lab` target, account ID**: taken from the workspace client configuration, else from the identity store record of
  an earlier run of this deployment, else from `system.access.workspaces_latest` (if you can read it). Only if all
  three fail does an `account_id` widget appear (Account console: your profile menu, top right, shows the account ID).
  The `lab` target also gets the two optional `manual_*` widgets of the [manual fallback](#personas).

**Run all and confirmation.** The preflight cell shows the table and keeps it in the notebook session. The run cell
acts only on that report: it refuses if it had STOP rows, accepts it once, and first re-checks quietly that the
deployment still says the same (the same rows, the same inventory state and checksum, the same resume point). If
anything changed (for example a redeploy in between), it stops and changes nothing: run the preflight cell again. A
re-seal of the bundle inventory is bound to the checksum the preflight cell showed, so nothing it didn't show is ever
sealed. A preflight from an earlier session, another notebook or a typed-in copy is never accepted. Uninstall and the
evidence run are not in `RUN` at all. The `UNINSTALL` notebook's first cell creates its one setting, the **`confirm`**
dropdown (`false` / `true`, default `false`); RUN and EVIDENCE have no such widget. With `confirm` = `true` the uninstall
cell removes exactly what the plan cell showed in the same session (it stops if the deployment's resources or inventory
changed since, and refuses without a plan from this session). With the default widget setting (*Run Accessed
Commands*), selecting `true` re-runs the uninstall cell right away, because that cell reads the widget. **Set it back to
`false` afterwards**: while it is `true`, Run all removes the lab. After a successful uninstall the notebook resets it
itself: a widget value can't be set from code, so the uninstall cell removes the widget and the next cell re-creates it
at `false` (a widget can't be re-created in the cell that removed it). The widget's value isn't part of the notebook
source, so it never ends up in a Git commit.

## Run
`run` starts with **preflight**: a short table with one row per item and a status:

| status | meaning |
|---|---|
| `will run` | what run will do or create (personas, run-time grants, dashboard, the steps of the suite, the evidence schedule) |
| `will SKIP` | a test that will SKIP, and why (for example no vector search endpoint) |
| `manual step` | something only you can do (M-xx, the identity checklist); never blocks the run |
| `STOP` | must be fixed first (not an admin, no warehouse, not installed, a same-name identity the lab didn't create, ...) |

With any STOP row nothing happens. Otherwise run asks for confirmation (shell: `y`, or `--yes`; `RUN` notebook: the
run cell, which acts only on the preflight the preflight cell above it showed in the same session) and only then
changes anything. Then:

* **audit target**: `<prefix>_audit` (read-only checks), then the results.
* **lab target**: personas (skipped when already bound) → `<prefix>_setup` (synthetic data, UC policies, masked notes,
  Genie Agent, GenAI objects; it also grants `USE SCHEMA` and binds the model service's EXECUTE grants and the
  clinicians' rate limit) → the three persona jobs → `<prefix>_collect` → `<prefix>_audit` → results → one run of
  `<prefix>_evidence` scheduled about 24 hours later (audit logs and gateway usage arrive late; until then O-01 …
  O-03 and G-04 are PENDING). Before the persona jobs the runner gives each persona `CAN_READ` on the folder that
  holds the deployed notebooks (with a before/after receipt) and sets **`run_as`** on each persona job and verifies
  it, before every run. The probe also checks it runs as exactly that persona (`expected_principal`): if not, the
  persona job **fails** without writing results, and the runner records the SKIPs itself. The runner also gives the
  persona groups **`CAN_USE` on the warehouse** (only where a group has no entry yet, each with a before/after
  receipt; uninstall removes exactly that entry). A persona that still can't use the warehouse records T-02 as SKIP
  with the reason instead of failing its job.

**Idempotent and resumable.** Every step is logged in `lab_runner_steps` under one suite run ID. If a step fails, the
run stops (collect and audit never run on partial persona results); fix the cause and run again: it resumes the
unfinished suite at the first step that didn't succeed and reruns every step after it. When the last suite finished,
the next run starts a fresh suite (for example after you attached the M-04 guardrail). Waits are bounded per job;
the persona probe keeps its 65-second pauses for the rate-limit test.

**Evidence run (latest suite only).** The runner sets the evidence job's parameters for the suite and its one-off
schedule in two separate updates and reads each back; the schedule is recorded only once it reads back as set.
Only the latest suite has a scheduled evidence run: a new suite replaces a pending one for an earlier suite (`run`
warns, and that suite's O-01 … O-03 / G-04 stay PENDING). If the schedule can't be set, `run` says *not scheduled*;
the next day run `./lab evidence` (Git folder: the `EVIDENCE` notebook), which runs the job for the latest finished suite with
its persona IDs and sealed table IDs.

**Run modes.** An `audit` install runs **AUDIT** only. A `lab` install runs **LAB** (personas, sandbox, every test:
`./lab run`, the `RUN` notebook) and **AUDIT** (only the read-only workspace checks, no personas, no evidence run:
`./lab run --audit`, the `RUN_AUDIT` notebook), both into the same tables of that install. The audit job gets the
mode as its job parameter `mode` (default: the install's target). An unfinished run is resumed only by a run of the
same mode; the evidence run belongs to the latest finished LAB run.

**Run register.** `suite_runs` holds one row per run: `run_id`, `mode` (AUDIT | LAB; rows of earlier versions say
audit / demo), `started_at` and `finished_at` (UTC), `status` (RUNNING, SUCCESS, FAILED), `run_by`, `started_from`
(shell | git_folder), the bundle deployment `bundle_seq`, the `git_commit` where known (the checkout's, or the Git
folder's head), the `warehouse` name, the `display_timezone` of the deployment (the bundle variable, as the deployed
audit job's parameter `display_timezone`; NULL if it isn't a time zone ID) and the counts `n_pass` … `n_missing` at
the end of the run (the evidence run
refreshes them when the runner starts it). `test_results` stays keyed by `run_id`; evidence results attach to their
LAB run. The runner writes the row before the first job and completes it at the end, each write after the sealed
table ID check; a table of an earlier version gets the missing columns added (never fewer, never retyped).

**Results dashboard.** A bundle resource of both targets (`resources/results.dashboard.yml`, generated by
`scripts/gen_dashboard.py`), one per install, deployed into the bundle folder and bound to `${var.warehouse_id}` and
the lab schema. Exactly two global filters: **MODE** (AUDIT / LAB) and **RUN**: every run of the selected mode, shown
as its start time in the display time zone and the last 6 characters of its run ID (`2026-12-13 16:27 Asia/Singapore ·
2a0197`; the whole run ID where two of those collide; ` (unfinished)` while a run is still running or never
completed), newest first, its options cascading from MODE. Every label names exactly one run, also for two runs in the
same second or in the hour a DST change repeats, and selects exactly that run. Both are dataset parameters whose empty
default means *the latest*: MODE = the install's mode (LAB if it has LAB runs, else AUDIT), RUN = the latest
successful run of the selected mode (else its latest finished run, e.g. FAILED, else its latest run), so a run that
failed before recording anything doesn't hide the last good one; FAILED runs stay listed and selectable, and a shown
FAILED run says so in its status (*FAILED: no results recorded ...* when it has no results). The Results and Compare
pages show which run that is, and when the shown data was queried
(*Data as of*). Pages: **Overview** (the latest successful AUDIT and LAB run side by side, by the same rule, not filtered), **Run
history** (every run of the mode: a chart with one point per run at its start time and one line per status, PASS …
MISSING, and a table with time, user, duration, counts), **Results** (test by test for the selected run; status, layer
and persona are table columns, not filters) and **Compare** (the tests whose status changed since the previous run of
the same mode) and **Inventory** (the configuration inventory of the selected run, below). Counts on the dashboard are
live (they include results the scheduled evidence run added). An unfinished run's results are partial: its status
reads `RUNNING (unfinished: partial results)`, a test without a result yet reads *not recorded yet*, and on Compare it
is *not recorded yet (run unfinished)* rather than a change.

*Times.* Stored times stay UTC (`TIMESTAMP`). Lakeview shows a `TIMESTAMP` as the SQL warehouse session renders it
(UTC unless an admin set the `TIMEZONE` SQL configuration), not in each viewer's browser time zone, so the dashboard
converts every time it shows to the display time zone: the `display_timezone` the latest run recorded (the runner
records UTC, and logs it, when the deployed value is missing or not a time zone ID), else UTC (runs of earlier
versions, before their register gets the column on the next run). The conversion starts from the stored UTC instant
and doesn't depend on the warehouse session's time zone, DST changes included; `scripts/check_dashboard_live.py`
checks it read-only on an installed lab (see [contributing](contributing.md)). *Freshness.* Lakeview keeps a dashboard
result cache for up to 24 hours, and a new run does not invalidate it
([caching](https://docs.databricks.com/aws/en/dashboards/caching)): a run that finished after the dashboard last
queried may be missing from RUN, Run history and the default selection until the cache refreshes. *Data as of* on the
Results and Compare pages shows the age; **Refresh** (top right of the dashboard) reruns every query.

Preflight shows the dashboard and the warehouse it uses; uninstall trashes it only as
this deployment's own resource (below), and drops the tables with the run history; the CSV export of every run
remains.

**SQL warehouse.** The runner never picks one: every job gets the deployment's `warehouse_id` and preflight shows it
(name, type, size, state, existing or the lab's own). Preflight stops if it is unset, not accessible, or not the one
`./lab install` chose. The Git-folder choice in `databricks.yml` is exactly one include line: neither makes strict
validation fail ("no value assigned to required variable warehouse_id"), both too ("multiple resources or scripts
have been defined with the same key: lab_warehouse"; `warehouse/existing.yml` carries a script of that name as its
marker). Before a choice-B deployment exists, `./lab install --create-warehouse` (and `./lab preflight`) check that you
may create a serverless warehouse; the Git-folder notebooks need a deployment first, so there Deploy reports it.

**Configuration inventory.** The audit job's `inventory` task (`src/notebooks/22_inventory.py`, both targets, both run
modes) records how the workspace is configured, without judging it: one **INFO** row per check in `test_results`
(no expected value, never PASS / FAIL), titled *&lt;area&gt; (inventory)* in the existing categories (P-09 … P-16,
A-06, A-07, G-05, T-03 … T-06, B-10 … B-12, S-02, S-03, V-03, R-02, C-03, C-04, O-04; `expectations/controls.yml`,
`kind: inventory`), and its records in `test_results_detail`, a protected results table like `test_results` (its
absence is recorded before the first writer, its ID sealed after creation, every write checked against that ID; a
generation sealed before this table existed gets it created and sealed on its next run, and uninstall drops it only
on an exact ID match). Each record has `scope` (account, workspace, metastore, catalog, schema, object),
`object_type`, `object_id`, `api` and `key`, `explicit_value` (set at this scope) and `effective_value` (in force),
`inheritance` (set_here, inherited, default; empty when unknown), `collection_state` (observed, empty, partial,
denied, not_exposed, not_collected, not_tested) and `attributes`. Unknown values stay empty. The summary row has the
check's own state: `empty` only when every read succeeded and returned nothing, the failure state when every read
failed, `partial` when some reads failed or a listing stopped at the time limit (page tokens are followed to the end
within one overall limit; counts from such a listing are lower bounds and the check is marked truncated). Users appear
only as their type (`user`), groups by name, service principals by application ID; object names are stored as they
are. Free-text values (also in `test_results`) pass a small backstop: e-mail addresses become `<email>` and
`/Users/<x>` path segments `/Users/<user>`; keys, enums, privilege names and ACL levels are never changed. Settings
that hold recipients, users, principals or free text keep only whether a value is set and how many entries it has. At most 2000 detail rows per check; the summary row says when a check was
truncated.

* **Workspace items** (shell and Git folder): read with the credentials of the identity running the job, through GET
  requests and SELECT statements only. Run it as a workspace and metastore admin for a complete picture; what the
  caller can't see is `denied` or missing from a list.
* **Account items** (P-10 account settings, P-11 OAuth app connections, P-14 account IP access lists, P-15 network
  policies and the workspace attachment, C-04 budgets): only from the shell with an account CLI profile of your own
  account-admin login, `./lab run --account-profile <profile>` (on a lab install `./lab run --audit --account-profile
  <profile>`; also `./lab preflight --account-profile <profile>`). Never a service principal: a profile with client
  credentials is refused. Preflight checks that the profile's account contains this workspace (its ID as the
  workspace reports it, and its deployment name). The runner reads them after the audit job, GET requests only, and
  writes their rows after the sealed table ID check. On large accounts only counts plus what concerns this workspace
  are recorded: the attached network policy and its ingress / egress modes, the account resource policy (enforced or
  dry run), account IP access list counts, the counts of budgets and budget policies and those that target this
  workspace (name, whether alerts and blocking actions are configured, threshold count; never amounts). OAuth app
  connections: every published and custom integration with its name, published or custom, whether it is one of the
  AI-assistant integrations the account setting `ai_assistant_oauth_apps` covers (Claude, Claude Code, ChatGPT,
  Codex, Cursor) and that setting's value, scopes (`all-apis` or narrower; `user_authorized_scopes`), confidential or
  public client, redirect host classes (loopback or remote; hosts only), token lifetimes and refresh-token settings,
  creation time, and the words in its name or redirect hosts that suggest an AI assistant or MCP
  client. Without `--account-profile`, and always from the Git-folder notebooks, these items are recorded as
  `not_collected` ("run from the shell with an account profile").
* **Dashboard**: the **Inventory** page shows the summary rows and the records of the run the MODE and RUN filters
  select, with a Category filter on the page. The CSV exports (`./lab results`, the uninstall export) include the
  detail rows (`row_kind` `inventory_detail`).

## Results
`results` shows the run the dashboard's Results page shows by default: the latest successful run of the install's
mode (`./lab results --audit`: of AUDIT), else its latest finished run, else its latest run. Its first line says which
and why, e.g. `latest successful LAB run <A> (the newer run <B> FAILED: no results recorded; show it with ./lab results
--run <B>)`; `latest finished LAB run <A> (FAILED; no successful LAB run)` or `latest LAB run <A> (unfinished; no
finished LAB run)` in the fallbacks. `./lab results --run <run ID or its tag, e.g. 7bf7ba>` shows that run. It shows
the run exactly as the dashboard's Results page does: **MISSING** (no result recorded), **PENDING** (the
evidence run hasn't happened yet), every **MANUAL** test with its instruction, the manual steps M-01 … M-14, the
scheduled evidence run and the dashboard link. The shell also writes `evidence/results-<target>-<suite>.csv` with a
`.meta.json` (sha256), never overwriting an earlier export.

## Personas
`lab` target only. For each persona name (`<prefix>-clinician`, `-pii-reader`, `-outsider`; groups
`<prefix>_clinicians`, `_pii_readers`, `_all_facilities`, `_outsiders`) the runner decides first (preflight shows the
decision), then creates:

1. **Service principals** through workspace SCIM, with the marker externalId `genie-governance-lab:<name>` and the
   entitlements *Workspace access* and *Databricks SQL access*. This creates an **account** service principal and
   assigns it to the workspace.
2. **Account groups** through the account SCIM proxy of the workspace, with the same marker.
3. **Membership** (clinician -> clinicians; PII reader -> PII readers and all facilities; outsider -> outsiders) and
   **workspace assignment** of the groups (User).
4. **Service Principal User** on each persona for you, so you can set them as job `run_as`.

**Identity store.** Each identity gets a **receipt** right after it is created (creation proof: no identity of that
name existed before; the marker was sent) in `<catalog>.<schema>.lab_identity_receipts`, and the personas' current
identities are **bindings** in `lab_persona_bindings`. Receipts are never overwritten; bindings can change (manual
fallback). Both are bound to the account ID, workspace ID, bundle target, deployment folder and lab names. Both tables
must have been created by this runner: a sealed creation record with their table IDs is kept in the deployment
folder (`runner/identity_store.json`), and a table that exists without it is never trusted. Before every use the
runner checks the tables' **effective** (including inherited) privileges: if anyone but you can write them, or you
don't own them, it stops. Reads are retried for eventual consistency. A same-name identity the lab has no receipt
for is **never adopted**: the action stops before creating anything.

**Manual fallback (pre-provisioned personas).** If any step is refused (403, policy), the runner prints the exact
console steps and stops. After an account admin or your IdP created the identities, give
`manual_app_ids = <clinician>,<pii_reader>,<outsider>` (application IDs) and
`manual_groups = <clinicians>,<pii_readers>,<all_facilities>,<outsiders>` (the `RUN` notebook's two optional widgets,
created for the `lab` target only, or
`./lab install lab --manual-app-ids ... --manual-groups ...`) and run again. The three application IDs and the four
groups must all be different. The fallback needs no account-level SCIM read: it checks the identities through the
workspace (each group must be an account group assigned to the workspace). Provided identities are bound as
`provided` and **never deleted** by uninstall; receipts of identities the runner created earlier are kept, so
uninstall still removes those. You still need the Service Principal User role on each.

## Uninstall
* The plan (`./lab uninstall --plan`; the `UNINSTALL` notebook's plan cell) changes nothing: it runs the teardown job
  as a dry run and lists the identities, the dashboard, the evidence schedule and the bundle resources that would be
  removed.
* `uninstall` shows the same plan, asks for confirmation (shell: `y`; `UNINSTALL` notebook: the `confirm` widget set to
  `true`; the uninstall cell then removes only what the plan cell showed, and stops if the deployment changed since),
  then (resumable: run it again after fixing whatever stopped it):
  1. exports the latest suite to your home folder (`genai_governance_lab_exports/`, CSV + checksum metadata). If no
     results table exists, it skips the export only with positive evidence that no suite ran in this generation: the
     generation record shows no `run` and the runner's step log records no step. Otherwise it stops with *results
     missing for a generation that ran* and removes nothing (restore the tables, or check by hand). It then
     writes a **sealed checkpoint** (sha256: the deployment generation, the export, the identity receipts, the phases
     done) to the deployment folder and your home folder (`teardown-checkpoint-<binding>-<generation>.json`). A retry
     reuses the verified export, so it still works after the results tables are gone, and resumes from the checkpoint
     even after the deployment's jobs are gone;
  2. runs `<prefix>_teardown` (lab target; deletes only what `lab_manifest` records) and stops if anything fails. The runner
     passes the generation's sealed IDs to this job; it keeps the protected results tables and manifest for manual
     review unless every live protected-table ID still matches, so the teardown can be retried safely.
     In both targets, before the generation's first `run`, the runner records whether each protected results table
     (`suite_runs`, `test_catalogue`, `test_results`, `lab_setup_status`) was absent. On the first run, the runner uses
     plain `CREATE TABLE` for each one, reads the UC IDs immediately, and seals the complete set before launching any
     job; a table that appears after the absence check stops the run for manual review. Every job receives those IDs.
     Later runs update rows in place and keep the same IDs. Before
     every `run`, the runner verifies every recorded ID; it also passes those sealed IDs to the jobs, whose
     shared write guard checks the target table again immediately before every write and never recreates a table with
     a sealed ID. Any missing, changed, unreadable or unsealed ID stops downstream writes. **The audit target**
     has no teardown job, so the runner itself removes their results tables with the same exact-ID proof. In both
     teardown paths, every protected table is checked first:
     a table may be dropped only if its live table ID equals the recorded one, and a table that is already gone is
     fine. If any table existed before the first run, has no recorded ID, or has a different ID (it was replaced),
     nothing is dropped: the tables are listed for manual review and the teardown stops. Otherwise each table is
     dropped (`DROP TABLE`, never `CASCADE`) and verified gone. This phase is resumable: a rerun after a partial drop
     treats the dropped tables as gone and drops the rest;
  3. removes the ACL entries the runner added (`CAN_READ` on the notebooks for each persona's application ID,
     `CAN_USE` on the warehouse for each persona group), each only if it is still exactly that entry. A group entry
     is removed only while the group of that name is still the group recorded when it was added (same immutable
     ID, same name, the only group with that name); a renamed, replaced or duplicated group is manual review, checked
     before any ACL is changed. The `<prefix>_teardown` job applies the same rule to the endpoint ACL entries it
     removes. Then it deletes only
     identities with a **receipt**, only if the live ID, displayName and (service principals) applicationId all
     match it, and verifies each is gone. Only a structured not-found counts as gone, never an error message.
     Provided identities are released, not deleted. Anything else is **unresolved**: it stays recorded and the
     teardown stops before touching the schemas or jobs.
     **Exception: service principals waiting for an account admin.** Where the account refuses a workspace admin's
     delete of an account service principal (checklist item 7), that is not a failure: the runner removes the
     service principal's workspace assignment instead (verified, only if it still matches the receipt), records it
     as *pending account admin* and goes on. Everything else is removed as usual; uninstall then ends by listing each
     waiting service principal (name, account ID, application ID) for an account admin (Account console > User
     management > Service principals). Afterwards run `uninstall` again: it resumes from the sealed checkpoint in
     your home folder (also when the identity store and the deployment folder are already gone; the receipts are
     kept in that checkpoint, verified by its checksum), confirms each one is gone (structured 404) and completes;
  4. removes this deployment's own bundle resources, each only if its ID is in the bundle state **and** under the
     same key in the sealed inventory (raw bundle state alone is never enough; any entry that doesn't match stops
     the whole uninstall before anything is removed, and the plan already stops): model service,
     the results dashboard (only if its ID is in the bundle state **and** the sealed inventory and it still lives in
     the deployment folder), the
     runner's own tables (each verified as the runner's), then each lab schema **only if it is empty** (tables, views,
     functions, volumes, models, AI services and connections are checked; anything left is listed for manual review
     and nothing is dropped; never `CASCADE`), then the jobs, then (choice B only) the lab's own SQL warehouse (only
     if its ID is the sealed inventory's `lab_warehouse` and it still has the lab's name and tag; an existing
     warehouse is never in the bundle state and is never touched beyond the `CAN_USE` entries above), and finally the
     bundle's deployment folder. The folder is never deleted recursively, and where an
     object sits is never taken as proof of ownership. An object is deleted only if the **sealed inventory** names it.
     The inventory is every file the bundle deployed (exact path and type, from its `state/deployment.json`), the
     IDs of every bundle resource from its bundle state (jobs, schemas, model service, dashboard and, choice B, SQL
     warehouse), its deployment ID and seq, the expected folders and a checksum, kept in the sealed generation
     record. Every job update, run and delete, the grants and the uninstall are checked against it. An inventory
     sealed by the previous version: see [Upgrading from a previous-version seal](#upgrading-from-a-previous-version-seal). It is never
     sealed silently, the first time included: on a fresh installation preflight lists the complete initial inventory
     and its checksum, and the confirmed `run` (or the confirmed uninstall of an installation that never ran) seals it
     only if the live record still has exactly that checksum, before it changes anything else; `./lab install` seals
     only the record its own deploy wrote (read right after the deploy: same deployment ID, advanced seq, same
     checksum when sealed). An authorized redeploy re-seals it: `./lab install`, or a `run` you confirmed
     after preflight showed *re-seal*. Preflight lists **every** added, removed and changed entry (a full table, never
     cut short) and the checksum of exactly that inventory; the confirmation is bound to that checksum, and if
     `deployment.json` changed in between, the re-seal stops and asks you to run preflight again. Every synced entry
     must also exist in the bundle source the runner runs from (your checkout or Git folder: same path, same notebook
     or file type); an entry without one is refused even when confirmed, for `./lab install` too. A redeploy whose
     content is identical (only the bundle's seq moved) is re-sealed without asking, after the same source check. A changed `deployment.json` with the same ID
     and seq is an unexplained change: preflight shows STOP and uninstall deletes nothing. Uninstall uses only the
     sealed inventory; the live `deployment.json` is just a consistency check (any difference: manual review, nothing
     deleted). Before the first deletion the inventory is copied into the uninstall checkpoint (deployment folder and
     home folder), and a resumed uninstall uses that copy, so it can still finish after `deployment.json` itself was
     deleted. The bundle's and the runner's own record files are deleted last. Besides the inventory, only the
     runner's own records and the sealed dashboard (by ID) are deleted; folders only if they are on the
     sealed folder list and empty by then. Anything else (a file under `state/` or `artifacts/` the bundle didn't
     record, an extra folder, a same-name dashboard the lab has no record of, a file of an earlier lab version) is
     listed for manual review: nothing in the folder is deleted and uninstall stops; run it again once you removed or
     moved those items. The Git folder is not touched.

**Deployment generations (install again after an uninstall).** A deployment's first `run` (in
**both** targets: an audit run creates a generation too) or `uninstall` records a **generation ID** in its
folder (`runner/generation.json`, sealed and bound to the workspace, target, folder, lab names and the deployed audit
job). `preflight`, `results` and `uninstall-plan` only read it. The persona step and `run` also note in the
record that they started, before they change anything. The identity store, every receipt, every step-log row and
every checkpoint carry the generation. Teardown deletes the folder, so deploying again starts a **new generation**, and nothing recorded for an earlier
generation is reused: a checkpoint of another generation stops the teardown instead of being resumed, and an earlier
generation's *complete* checkpoint is never looked at for the new one. Without a live deployment, teardown resumes
only the single unfinished checkpoint of this lab binding, and only if neither the folder nor the identity store shows
a newer generation.

*Installing again after an uninstall:* teardown removes the deployment folder directly (not through `bundle destroy`),
so a deploy that reuses an old local bundle cache can skip uploading the notebooks it believes are already there
(seen with the CLI: `Files: 0 uploaded`). The runner checks that every notebook the action's jobs use exists
(`preflight`: all jobs; `run`: setup, the persona jobs, collect and audit, or audit only for the audit target;
uninstall: the teardown job) and stops with this hint before any job starts. `./lab uninstall` removes the local
`.databricks/bundle/<target>` cache itself, so a later `./lab install` uploads every file again.

**"Gone" means a structured not-found** in both the runner and the `<prefix>_teardown` job (SDK `NotFound` /
`ResourceDoesNotExist`, a not-found error code, an HTTP 404, a not-found Spark error class). A permission error or a
503 never counts as gone, even if its message says "not found"; the step stays unresolved and the manifest and results
tables are kept for a rerun.

Nothing else is removed. Account admins should still check their IdP (checklist item 2).

### Upgrading from a previous-version seal
The previous version sealed only the dashboard and the lab warehouse. Its jobs, schemas and model service are then
**unproven**: the bundle state could have been changed since, and a confirmation can't prove it wasn't (checking that
the declaring YAML file exists proves nothing about the IDs). So they are never sealed by a confirmation:
* `run` (shell and RUN notebook) stops with a STOP row: *redeploy to upgrade*.
* **Upgrade** with `./lab install <target>` from a shell checkout: its own deploy is verified (same deployment ID, seq
  advanced, the record read right after the deploy with exactly that checksum) and re-seals every resource kind. A
  Git-folder Deploy can't prove that the resource IDs were created by that deploy, so it doesn't upgrade the seal.
* **Uninstall** without upgrading: it exports the results and removes the identities (receipts), the audit results
  tables (sealed IDs) and what the old seal proves (the dashboard, the lab warehouse), never touches the unproven
  jobs, schemas and model service (not even the evidence schedule or the teardown job), lists them for manual review
  and keeps the deployment folder (its bundle state lists them) and the checkpoint. Remove them by hand, or upgrade
  and run uninstall again.

### What else is checked by ID
* The model service's **inference table** (`<prefix>_chat_payload`): `run` records whether it was absent before the
  first request and, the first time the runner sees it (after each step, at the end of `run`, after `evidence`, at
  the start of uninstall), its Unity Catalog table ID (sealed generation record). With a recorded ID, uninstall drops
  it only while it still has exactly that ID (proof `recorded_id`, always preferred). Seen live: the platform creates
  the table when Deploy creates the service, before the first run, so no ID can be recorded. Then the uninstall's
  model service step, while the service still exists, drops it only if all of these hold, read live right before the
  drop (proof `ownership`): the service is the sealed lab service with the sealed ID; the table is exactly the one
  named in that service's own inference-table configuration; it is in the sealed lab schema; its owner is the
  deployer (the identity that created the sealed generation record); and it was created no earlier than the service
  (the service's `create_time` less 60 s, because the platform creates the table while it creates the service and
  stamps `create_time` when that finishes, seen live 2 s later; or the generation start, strictly, only if the
  service has none). Names compare as Unity
  Catalog does (no backticks, case-insensitive), owners case-insensitively. Immediately before the drop (either
  proof), the table is read again and must still have the decided table ID and owner, in the lab schema; else it
  isn't dropped. `DROP TABLE`, never `CASCADE`. The proof path used (or why none held) is recorded in the uninstall checkpoint
  (`inference_table_proof`) and shown in the uninstall output. A table that fails or can't read any of these, or
  whose recorded ID no longer matches, is **left for manual review**: never dropped, listed at the end with the
  reason, and with it the lab schema that holds it and the deployment folder (its records); everything else is still
  removed, and uninstall resumes once you resolve them. Only in that fallback: drop the table by hand if it is the
  lab's, and run uninstall again.
* The sandbox's **tables, functions and ABAC policies** (`lab_manifest`): the setup records each object's immutable
  Unity Catalog ID (table ID, function ID, policy ID) right after creating it; the teardown job drops an object only
  while its live ID matches. A replaced object, or a row from an older setup without an ID, is kept and listed for
  manual review, and the manifest is kept so the teardown can resume. Vector search indexes, experiments and the
  governed tag are removed only with a creation-proof row (absent before, created by the lab) whose live object still
  matches it (index: endpoint and source table; experiment: its path).

## What stays manual
M-01 … M-14 in [manual-steps.md](manual-steps.md) (the guardrail policy M-04 in particular), the account-level
checks (`scripts/account_checks.py`), and the checklist above. None of them blocks a run: preflight and `results` list
them, and the affected tests show MANUAL with the instruction.

Also manual: anything uninstall lists for **manual review** instead of deleting, because it can't prove the object is
the lab's. Check each item, remove it by hand if it is, then run `uninstall` again (which treats what is gone as
done). The cases are:
- audit results tables that existed before the deployment's first run, have no recorded table ID, or were replaced;
- identities or ACL entries whose live state no longer matches their receipt;
- a results dashboard or lab SQL warehouse whose ID isn't in the sealed inventory, a dashboard moved out of the
  deployment folder, a lab warehouse that was renamed or lost its tag;
- anything in the deployment folder the lab can't prove it created (see the last uninstall phase);
- Genie spaces without creation proof;
- objects left in a schema after the scoped cleanup.
