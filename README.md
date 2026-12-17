# GenAI governance lab

A hands-on lab that tests GenAI and Genie governance controls in your own Databricks workspace and records the
evidence. It ships as a [Declarative Automation Bundle](https://docs.databricks.com/aws/en/dev-tools/bundles/) and
accompanies the companion deck on governing GenAI and Genie. Controls it can't test automatically are covered by
[manual steps](docs/manual-steps.md) or listed as [gaps](docs/gaps.md).

## Two targets
* **`audit`**: read-only checks of an existing workspace, such as residency, partner-powered AI, IP access lists,
  token lifetime, CSP, warehouse timeout, who may build AI services, *Enforce Unity Gateway*, the legacy AI endpoint
  inventory and Singapore identifier tags vs ABAC masks. Installs only a results schema and one job; the run adds
  the results dashboard. No personas, no sandbox data, no grants.
  It also records a neutral **configuration inventory** (INFO rows, no expected values, no verdict), titled
  *&lt;area&gt; (inventory)* in the existing categories: workspace and account settings and previews, OAuth app
  connections, tokens, IP access lists, network policies, metastore and region (P-09 … P-16), Genie settings and
  Genie Agents (A-06, A-07), Unity Gateway services (G-05), MCP settings, MCP services, connections and skills
  (T-03 … T-06), builder privileges, privileges of all account users and governed tags (B-10 … B-12), serving
  endpoints and Apps (S-02, S-03), AI Search (V-03), Knowledge Assistants and supervisor agents (R-02), warehouse
  timeouts and budgets (C-03, C-04) and system table availability (O-04). Workspace items are read with the caller's
  credentials; account items need an account login and are collected only from the shell
  (`./lab run --account-profile <profile>`; otherwise they are recorded as `not_collected`). Every read is a GET or a
  SELECT, and users are recorded only as their type. Records: `test_results_detail` and the dashboard's Inventory page.
* **`lab`**: a sandbox with synthetic patient data, Unity Catalog masks, a row filter and ABAC policies, plus every
  test, including the audit checks. Three persona service principals exercise each GenAI surface:

| Surface | What the lab tests |
|---|---|
| Genie Agents | masks and row filter apply per user; no CAN RUN, no answer |
| Unity Gateway model service | EXECUTE grant, per-group rate limit, guardrail blocks an NRIC prompt, inference table |
| AI Functions | `ai_query` only sees what Unity Catalog lets the caller read; `ai_mask` on free text |
| Vector / AI Search | SELECT on the index; retrieval returns only masked text |
| MCP and agent tools | only granted groups can call a UC-function tool; the DBSQL MCP applies masks |
| Model serving | CAN QUERY; who can create services, connections and external-model endpoints (B-01 … B-09) |
| MLflow traces | experiment permission |
| Platform | region, in-Geo enforcement, partner-powered AI, CSP |
| Singapore identifiers | an ABAC mask covers every column tagged `class.sg_nric`, `class.sg_fin` or `class.sg_work_permit_number` |

A test passes only on positive evidence: exact seeded values, an error that names the object under test, or a
non-empty answer. Anything else is SKIP (with the reason), MANUAL (with the instruction), INFO or FAIL. Results land
in `<catalog>.<prefix>_genai_<target>.test_results` and on the dashboard **GenAI governance lab – results**, which
shows the latest run and marks missing tests.

## Quickstart
Settings: **catalog** (existing), **prefix** (names everything the lab creates; default `lab`), the **SQL warehouse**
(your choice, never picked for you: an existing warehouse, or a dedicated lab warehouse that the bundle creates and
uninstall deletes) and, for `lab`, your **account ID** (Account console > your profile menu). Optional endpoints (a vector search endpoint and a synthetic agent, each tagged `lab_synthetic=true`, and a
Knowledge Assistant) are discovered, or their tests SKIP with the reason.

### From a shell
Needs the Databricks CLI (signed in: `databricks auth login -p <profile>`) and Python 3.10+.
```bash
./lab install lab -p <profile>      # or: ./lab install audit -p <profile>   (asks, previews, confirms, deploys)
                                    # the SQL warehouse: a numbered list (1 = create a dedicated lab warehouse,
                                    # then your warehouses); non-interactive: --warehouse <ID|name> or
                                    # --create-warehouse
./lab run                           # shows what it will do, asks, runs; run again to resume
./lab results                       # latest successful run; MISSING / PENDING / MANUAL; CSV in evidence/
                                    # (says which run and any newer FAILED one; --run <tag> picks one)
./lab uninstall                     # shows the plan, asks, removes everything the lab created
```

### From a Git folder (no CLI)
1. Clone this repository as a **Git folder**; edit `catalog` / `prefix` in `databricks.yml` and choose the SQL
   warehouse there: uncomment exactly one of the two include lines, `warehouse/existing.yml` (then put your warehouse's
   ID on its `default:` line) or `warehouse/lab_created.yml` (a dedicated lab warehouse). Deploy fails clearly with
   neither or both.
2. In the Git folder's bundle panel pick target **`lab`** or **`audit`** and click **Deploy**.
3. Open the **`RUN`** notebook (serverless) and **Run all**. Nothing to fill in: it detects your deployment and
   prints its target, catalog, prefix and SQL warehouse, then the preflight table, then runs, then shows the results.
   The run cell runs only if that preflight had no STOP rows, and only what it showed. It stops instead if nothing
   is deployed (Deploy first) or `databricks.yml` no longer matches the deployment (Deploy again); a `target`
   dropdown appears only if both targets are deployed.
4. At the end, the **`UNINSTALL`** notebook: Run all with its **`confirm`** widget at `false` (the default) shows
   the plan and removes nothing; to remove, set `confirm` to `true` (it removes exactly what the plan showed in that
   session), then back to `false` (after a successful uninstall the notebook resets it itself). **`EVIDENCE`** (`lab`, the next day) runs the evidence job
   by hand if the scheduled run didn't happen.

Both paths use the same runner (`src/lib/runner.py`), the same checks and the same safety rules. Details:
[docs/workspace-setup.md](docs/workspace-setup.md).

> **Upgrading from the previous version** (targets `demo`, `customer`, `customer_audit`, `workspace`, scripts such as
> `scripts/teardown.sh` or the `00_run_lab` notebook): remove that deployment **with the version that created it**
> (check out the earlier commit and run its teardown) before installing this one. This version doesn't recognise
> the earlier deployments, names or records, and never deletes what it can't prove it created.

## What `run` does
* **Preflight** prints a short table: *will run*, *will SKIP* and why, *manual step*, and *STOP* rows that must be
  fixed first. Nothing changes until you confirm: the shell prompt, or in the `RUN` notebook the run cell, which acts
  only on the preflight its preflight cell just showed.
* **Two run modes, one dashboard per install.** An `audit` install runs **AUDIT** only: the audit job, then the
  results. A `lab` install runs **LAB** (`./lab run`, the `RUN` notebook) and also **AUDIT** (`./lab run --audit`,
  the `RUN_AUDIT` notebook: only the read-only workspace checks, no personas), both into the same tables. Each run is
  one row of the run register (`suite_runs`: mode, start and end time in UTC, status, who ran it, from where, deploy
  seq, git commit, warehouse, display time zone, counts). The dashboard shows times in the bundle variable
  `display_timezone` (default `Asia/Singapore`). Its two filters, **MODE** and **RUN** (any run of the mode, by its
  start time and run ID tag), default to the latest successful run of the install's mode (else its latest finished
  one; FAILED runs stay selectable and say so); pages: Overview (latest AUDIT and LAB side by side), Run history
  (tests per status over time), Results, Compare (any two runs of either mode, picked with the page's own BASE RUN and
  COMPARE RUN filters; their first option, the default: the latest successful run of the MODE and the successful
  run of its mode before it; changes first). After a run, **Refresh** the dashboard if it doesn't list it yet (Lakeview
  caches results for up to 24 hours).
* `lab` run: personas → setup → three persona jobs → collect → audit →
  results, then one evidence run (audit logs, gateway usage, inference table) scheduled about 24 hours later, for
  the latest suite only. If the schedule can't be set and verified, `run` says so; `./lab evidence` (Git folder: the
  `EVIDENCE` notebook) runs it by hand.
* Grants, `run_as`, the model service's grants and rate limit, notebook read access and `CAN_USE` on the warehouse
  for the persona groups are applied at run time, each recorded so uninstall removes exactly it; no identity is
  referenced at deploy time.
* Idempotent and resumable: finished steps are skipped, an unfinished suite is resumed, a finished one is followed by
  a fresh suite.
* Manual steps (for example attaching the guardrail, M-04) never block a run; they are listed at the end and the
  affected tests show MANUAL with the instruction.

## Prerequisites
* A **workspace admin** with `CREATE SCHEMA` and `MANAGE` on the catalog. Run the audit as a **metastore admin** for a
  conclusive B-06.
* A SQL warehouse you choose (serverless recommended), or permission to create one (workspace admin or the
  `allow-cluster-create` entitlement, serverless SQL enabled) for the dedicated lab warehouse; serverless notebooks
  and jobs.
* `lab` only: permission to create account service principals and groups (or pre-provisioned personas, see
  [workspace-setup.md](docs/workspace-setup.md#personas)), and `SELECT` on `system.access.audit` and
  `system.ai_gateway.usage` for the evidence run.
* `lab` only: a workspace admin can create the persona service principals, but on some accounts only an **account
  admin** can delete them. Uninstall then removes everything else and lists the service principals for an account
  admin; run it again afterwards to finish. To avoid that, run the lab as an account admin, or have an account admin
  pre-create the personas (manual fallback: `manual_app_ids` / `manual_groups`).
* With *Enforce Unity Gateway* on, `databricks-*` pay-per-token endpoints are disabled, so tests that rely on them
  (V-01, V-02, S-01, F-02) report SKIP. See the [migration guide](https://docs.databricks.com/aws/en/ai-gateway/migrate-to-unity-gateway).

## Names
The visible name is **GenAI governance lab**. `prefix` names the schema (`<prefix>_genai_audit` /
`<prefix>_genai_lab`), the jobs (`<prefix>_audit`, `<prefix>_setup`, ...), the model service (`<prefix>_chat`) and the
personas (`<prefix>-clinician`, ..., groups `<prefix>_clinicians`, ...). Both targets can be installed side by side
with the same prefix.

## Safety and data
* **Synthetic data only.** Patients are labels such as `Test Patient 017`. NRIC-like values use invalid check letters,
  and phone numbers start with `5`, a level reserved in Singapore's numbering plan, so none is real or dialable.
* **Uninstall removes only what the lab can prove it created**, from its manifest, creation receipts and sealed
  records. Anything else is listed for manual review, and a stopped uninstall can be resumed.
* **Before sharing or publishing**, run `scripts/check_shareable.sh`, `python3 scripts/check_no_literal_pii.py` and
  `scripts/check_release.sh --range HEAD` (see `scripts/check_release.py` for what it checks).

## Docs
| Doc | Use it for |
|---|---|
| [workspace-setup.md](docs/workspace-setup.md) | Install, run and uninstall in detail (shell and Git folder), identity checklist |
| [runbook.md](docs/runbook.md) | Facilitator guide for a ~2-hour session |
| [controls-matrix.md](docs/controls-matrix.md) | Every control in the deck and how the lab covers it |
| [manual-steps.md](docs/manual-steps.md) | UI and account-console steps (M-01 … M-14) |
| [gaps.md](docs/gaps.md) | What the lab can't prove, and how each gap is covered |
| [evidence-template.md](docs/evidence-template.md) | Sign-off sheet (generated by `scripts/gen_evidence_template.py`) |
| [controls.yml](expectations/controls.yml) | Test catalogue with the expected result per persona |
| [contributing.md](docs/contributing.md) | Running the tests, what the guard tests check, the (not yet enforced) ruff style |

## Cost
A few minutes of serverless job and SQL compute per run, AI Functions on ~200 short notes, a few dozen Genie questions
and model calls, and a 200-row vector index on an existing endpoint. Genie usage by service principals is billed.
