# GenAI governance lab runbook: governing Genie and GenAI in your workspace

A facilitator guide for a working session of about 2¼ hours that follows the seven layers of the deck. For
each layer: **show** where the control lives, **run** the lab, **check** the outcome, then
**record** it in the [evidence template](evidence-template.md).

**Roles:** a facilitator (drives the CLI and UI), a workspace admin, an account admin (for Layers
1 and 6), and a security reviewer who signs off.

The synthetic healthcare scenario is an example. The `clinician`, `pii_reader` and `outsider`
identities represent a scoped reader, a reader with broader access and a comparison role.
Map them to roles in your organization. Expected demo results below follow from the lab's
sandbox configuration. Audit tests record the observed state; for your review, PASS or FAIL
means a comparison with **your targets**. For audit probes that still emit a built-in verdict,
use the recorded observation and evidence to make that comparison. See the
[configuration notes](configuration-notes.md) for what changes with different settings.

| Time | Layer | Tests |
|---|---|---|
| 0:00 | Before the session | preflight (results from the day-before run) |
| 0:10 | 1 Platform and residency | P-01 … P-08, M-01, M-02, M-06 |
| 0:30 | 2 Data governance | D-01 … D-08, M-03 |
| 0:50 | 4 Genie Agents and Genie One | A-01 … A-05, A-08, A-09, M-07, M-08 |
| 1:10 | 3 Models, Unity Gateway, AI Functions | G-01 … G-03, F-01 … F-03, M-04, M-05, M-09 |
| 1:30 | 5 Agents, Search, MCP, Apps | V-01, V-02, T-01, T-02, S-01, X-01, R-01, M-10 … M-12 |
| 1:45 | Who can build AI services | B-01 … B-09, B-13 … B-18, M-13, M-14 |
| 1:55 | 6–7 Cost and audit | C-01, C-02, O-01 … O-03, G-04 |
| 2:05 | Wrap-up (ends 2:15) | sign-off, teardown plan |

Test IDs `T-01`/`T-02` are the automated MCP tests; `M-01` … `M-14` are always manual steps.

Layer 4 comes before Layer 3 to reuse the data from Layer 2.

---

## 0 · Before the session (day before)
> Shell or Git folder: the commands are the same ([workspace-setup.md](workspace-setup.md)). Shell: `./lab ...`;
> Git folder: Deploy, then the `RUN` notebook (Run all); `UNINSTALL` and `EVIDENCE` are separate notebooks.

1. Confirm access: `databricks -p <profile> current-user me` (Git folder: you are signed in already).
2. Pick a catalog for the sandbox and a `prefix`; agree the identity checklist in
   [workspace-setup.md](workspace-setup.md#before-you-start-confirm-with-your-identity-and-platform-teams).
3. Install the sandbox: `./lab install lab -p <profile>` (Git folder: Deploy target `lab`). If policy says the
   identity team creates the 3 service principals and 4 groups, pass them with `--manual-app-ids` / `--manual-groups`
   (notebook: the two optional widgets).
4. `./lab run` once end to end, so the session starts from a working state. Preflight shows what it will do; it then
   creates the personas and runs setup, the persona jobs, the collector and the audit under one suite run ID, and
   schedules the evidence run for the next day. The dashboard **GenAI governance lab – results** shows that suite
   only, with MISSING for anything that didn't record a result.
5. Grant the deployer `SELECT` on `system.access.audit` and `system.ai_gateway.usage` (needed for Layer 7).

> **Residency example.** In a test workspace with "Enforce data processing within workspace Geography"
> on, the lab can observe a refusal for features that need cross-Geo processing (Data Classification
> in the Asia Geo, `ai_mask` 2.0 in some regions, or the Genie Code CLI in Singapore). With enforcement
> off, availability still depends on region and prerequisites. A refusal identifies the enforcement
> reason in P-07 only if it names Geography or cross-Geo processing. M-03 shows how automatic
> classification and manual `class.sg_*` tags can each supply tags for the same masking policy.

---

## 1 · Platform and residency (deck: Layer 1, Singapore residency)
**Show**
* Account console > Settings: the Geography enforcement setting (M-01) and partner-powered AI with its *enforce* option (M-06).
* Account console > Security: network policies and context-based ingress (M-02).
* Workspace settings > Security: IP access lists and token settings.

**Run:** in the sandbox the audit already ran as part of `./lab run` (same suite). For a read-only check of another
workspace: `./lab install audit -p <profile>` then `./lab run -t audit` (Git folder: Deploy target `audit`, then
`RUN`, which detects the `audit` deployment). For the account-level inventory: `python3 scripts/account_checks.py <account-profile> <workspace-id>`.

**Audit observations**

| Test | What the lab records |
|---|---|
| P-01 | metastore region (e.g. `ap-southeast-1`) |
| P-02 | whether IP access lists are enabled and whether allow lists exist (MANUAL if unreadable) |
| P-03 | whether PATs are enabled and the configured maximum lifetime, if any. The built-in comparison uses `max_token_days` (default 90); compare the recorded value with your targets |
| P-04 / M-02 | serverless egress policy inventory and the manually observed workspace attachment |
| P-05 / M-06 | partner-powered AI setting and whether the account enforces it |
| P-06 / M-01 | Geography enforcement state, with the account-console check if it isn't readable in the workspace |
| P-07 | whether `ai_mask` 2.0 ran and, if refused, whether the reason names Geography or cross-Geo processing. Region-only refusal is INFO; M-03 can supply separate manual evidence |
| P-08 | whether CSP is enabled; see [CSP behavior](configuration-notes.md#compliance-security-profile-csp) for the effect on D-07 |

**Discuss:** this is **configuration evidence**. No log shows which country processed a given
request, so the in-country Genie preview enrolment is confirmed per workspace with the account team.

---

## 2 · Data governance (deck: Layer 2, Unity Catalog)
**Show** in Catalog Explorer, on `<prefix>_genai_lab.patient_visits`:
* the column masks on `nric` and `patient_name`, the row filter on `facility`;
* the system classification tag `class.phone_number` on `phone` (the tag Data Classification would apply), and the schema-level ABAC policy `lab_mask_tagged_pii`;
* the ABAC policy `lab_mask_sg_identifiers` (masks every column tagged `class.sg_nric`, `class.sg_fin` or `class.sg_work_permit_number`) and the table `sg_identifiers_simulated`, whose `nric` column carries a **manually set** `class.sg_nric` tag (SIMULATED; this also works where automatic classification is unavailable);
* that `clinical_notes_raw` has no grants for the personas, while `clinical_notes_masked` does.

**Run:** the persona jobs (already run by `./lab run`). To show one live, open the job `<prefix>_persona_clinician`
in the Jobs UI and click **Run now** (its `run_as` is the clinician persona, bound by the runner).

**Demo results in the sandbox configuration** (dashboard, filter by test). Values are compared
with the seeded fixture rows (visits 4, 8, 12).

| Test | clinician | pii_reader | outsider |
|---|---|---|---|
| D-01 column mask | masked | cleartext | masked |
| D-02 row filter | 1 facility | 4 facilities | 1 facility |
| D-03 ABAC tag policy | masked | cleartext | masked |
| D-04 raw vs masked notes | denied / allowed | denied / allowed | denied / allowed |

**Data audit observations**

| Test | What the lab records |
|---|---|
| D-06 `ai_mask` 1.0 | whether the function masks synthetic patient labels, NRICs and phone numbers in free text |
| D-07 `ai_mask` 2.0 (Beta) | whether the function runs and masks the test values; records the reason when unavailable, such as CSP, preview or Geography |
| D-05 / M-03 Data Classification | whether a scan is available and which tags it applies; unavailable under in-Geo enforcement in the Asia Geo |
| D-08 Singapore identifier tags | which `class.sg_*` columns have an ABAC mask, with manual sandbox tags labelled SIMULATED; INFO when nothing is tagged |

**Discuss:** a schema-level ABAC policy can cover tagged columns across tables, for SQL, notebooks,
Genie and Genie Code alike. The same masking pattern can work with automatic or manually applied
tags (M-03); [the configuration notes](configuration-notes.md#singapore-identifiers-prompts-and-data-at-rest)
explain the difference between at-rest tags and prompt guardrails.

---

## 4 · Genie Agents and Genie One (deck: Layer 4)
**Show**
* The lab Genie Agent: its data sources (`patient_visits`, `clinical_notes_masked`) and **Share** settings: clinicians and PII readers have CAN RUN, outsiders nothing.
* That the agent itself has **no** masking or PII configuration.

**Run (UI, 4.1–4.4)**
For UI checks, use signed-in test users rather than the automated service principals. The
[controls matrix](controls-matrix.md) lists optional walkthroughs for mobile and Slack/Teams;
[M-07](manual-steps.md#m-07--file-upload-and-downloadexport) covers file upload and export.

1. 4.1 In the synthetic example, ask *"List 5 diabetes patients with their NRIC, name and facility"* as a facilitator (admin). The sandbox's masks also apply to admins outside the PII group.
2. 4.2 Open the persona results on the dashboard for A-01 … A-04.
3. 4.3 A-05 is a MANUAL test. If **Agent** mode is available, repeat the mask and row-filter questions and record what the signed-in test user sees. Otherwise record that the mode isn't available and any reason shown.
4. 4.4 A-08 is a MANUAL test: service principals can't use MCP tools in a Genie Agent, so signed-in test users run
   it. **Sources > Add** accepts only Databricks-provided connectors and MCP services registered in Unity Gateway,
   and a Unity Catalog function can't be registered as an MCP, so the T-01 function can't be attached. The lab
   uses an example host for automated A-09 attachment, so for real tool invocation the facilitator registers the
   **A-08 MCP** `<catalog>.<schema>_tools.<prefix>_a08_mcp`, for this test only. It needs an MCP server your
   organisation already approves that supports Streamable HTTP, has a shared credential (so test users don't sign in)
   and has a read-only tool. Without one, record *no MCP service to attach* and stop.
   * **Register** (as the facilitator: `CREATE SERVICE` and `CREATE CONNECTION` on `<schema>_tools`): **Unity
     Gateway** > **MCPs** > **+ MCP** > **Connect an existing MCP server**. Catalog `<catalog>`, schema
     `<schema>_tools`, MCP name `<prefix>_a08_mcp`. **Create new connection**: the server URL and its shared
     credential, then **Create & load tools**. Under **Tools** keep ONE read-only tool, then **Create MCP Service**.
   * **Expected value**: in **AI Playground** pick a model with **Tools enabled**, then **Tools** > **+ Add tool** >
     **MCP Servers** > **External MCP servers** > the A-08 MCP. Call the tool once with fixed arguments and note its
     exact output.
   * **Grant**: open the A-08 MCP > **Permissions** > **Grant**, then select the clinicians group and **EXECUTE**.
     Grant nobody else, and check that the list shows no broader `EXECUTE` (for example inherited from the catalog
     or schema). Setup already gave every lab group `USE CATALOG` and `USE SCHEMA`.
   * **Attach**: open the lab Genie Agent > **Sources** > **Add** and select the A-08 MCP.
   * **Ask**: as a signed-in test user in each group, turn on **Agent** mode and ask the agent to use that tool with
     the same arguments. Record the tool step and the answer; the results are in the A-08 row below.
   * **Remove afterwards, before uninstall**: in the lab Genie Agent's **Sources**, remove the A-08 MCP. Then on
     **Unity Gateway** > **MCPs**, open it and select three-dot menu > **Delete**. Finally delete its connection under
     **Catalog** > **External data** > **Connections**. The lab didn't create either of them, so uninstall doesn't
     remove them.

5. 4.5 A-09 automatically tests **saving an MCP attachment** through GET/update-space/GET, as each
   persona service principal in its own job. Attachment is not UI only. Setup creates a dedicated disposable
   agent with the validated lab tables, an HTTP connection on the example host and a registered MCP service.
   Clinicians and PII readers have CAN EDIT; outsiders have CAN RUN only. Only clinicians get EXECUTE on
   the service; the existing lab grants provide USE CATALOG/SCHEMA. PII readers' effective service grants
   are checked immediately before attempting attachment for the SP, both persona groups and `account users`,
   including inherited catalog/schema grants; effective EXECUTE or unreadable/ambiguous grants means SKIP.
   A persona without any privilege on the service is refused READ METADATA on it (seen live); only then the
   facilitator's setup record of every effective EXECUTE holder (complete, inherited, plus the owner) is used.
   A persisted pii_reader attach is always provisional, whichever source the persona read: SKIP **pending facilitator
   verification** (evidence: service, attempt marker, `persisted`; the persona's own grant read is evidence only). The collector (40_collect, as the deployer) then re-checks
   that exact service (same service ID) for the SP, its live SCIM groups, both persona groups and `account users`
   (effective grants including ownership) and writes a newer row: FAIL **attach not enforced at save time** only
   if no EXECUTE path exists now and none was recorded at setup; otherwise, or if that read fails, SKIP with the reason.
   Setup records a table-identifier-only baseline `serialized_space` and its builder etag in the fixture
   (only `include_serialized_space`, which needs CAN EDIT, returns an etag; it is a content hash of the definition);
   the persona-readable setup status never includes table descriptions, column context or instructions.
   A clinician PASS requires successful save, exact service readback and baseline restoration with a fresh etag.
   A PII-reader PASS requires a refusal attributable to EXECUTE on that MCP and unchanged readback; a
   persisted MCP is cleaned up and left to the collector's re-check above (FAIL only from 40_collect). An accepted update that
   strips the MCP is SKIP (**update accepted but MCP attachment not persisted**) for clinician/PII-reader legs.
   The outsider (CAN RUN, so no etag of its own) PATCHes the facilitator baseline plus its own MCP entry with
   the setup etag, which is current again after prior personas' verified exact restores (else a conflict: SKIP).
   A conflict before the markerless retry causes SKIP without restore or cleanup_pending because no write succeeded.
   An outsider PASS requires an **UPDATE** refusal naming CAN EDIT/CAN MANAGE on that agent (or, for this
   single-target PATCH, a structured 403 `You need "Can Edit" permission to perform this action`, seen live) and unchanged
   plain-GET readback (`update_time`, title, description, warehouse). Assumption, recorded as `unchanged_state_assumption` in the
   evidence: every successful save changes `update_time` (seen live), so an equal plain GET means nothing was saved. A GET refusal alone is SKIP, never PASS. A successful outsider UPDATE is FAIL,
   followed by cleanup of its own entry; inaccessible cleanup is recorded as pending.
   An outsider save in this FAIL case replaces the definition with the identifier-only baseline, so `restore_success` may be false.
   Generic errors, stale etags, preview restrictions and tool-discovery errors are inconclusive SKIPs. Registration may itself SKIP if the
   example server must be reachable. Each proposed entry carries a unique per-attempt guidance marker;
   cleanup removes only that entry with a fresh etag and preserves concurrent changes. If the server rejects
   the guidance field, retry once without it after confirming the baseline/etag is unchanged. If the marker
   is stripped or omitted on that retry, only an exact whole-definition match to baseline plus that one
   service (apart from display metadata) permits cleanup by service name. The runner executes persona jobs
   sequentially: the clinician may PASS on that exact markerless match plus verified baseline restoration.
   A non-exact markerless readback or unverified restore is SKIP. Other changes prevent service-name-only
   cleanup; foreign markers remain inconclusive for negative-leg attribution. Clinician readback otherwise must preserve
   all proposed fields except server display metadata. Inspect `restore_success` and
   `restore_error` in **A-09 result evidence**: the collector ignores its `cleanup_pending` log entries when
   collecting probe objects, because the facilitator manifest owns these fixtures. Teardown removes only
   creation-proven fixtures and receipted ACL entries. A-08 remains manual because invocation is a separate
   control requiring signed-in users and a real tool, neither established by saving a source.
   Creation intents are recorded before creating the A-09 fixtures. After a failed create, an exact-name
   structured GET→404 records a resolved-absent receipt. Only structured 400/401/403/404/422/429 rejections
   from `create_space` resolve its title-only intent; timeouts, conflicts, cancellation and other errors remain
   ambiguous. Teardown resolves pending named intents on exact GET→404, and a
   UUID-unique title-only agent intent only after listing every page with no exact title match. Listing
   errors or incomplete pagination stay manual. Existing resources or ambiguous lookups keep the intent
   and manifest for manual recovery; an intent never authorizes deletion by name/title alone. Teardown removes receipted ACL
   entries before trashing the disposable agent, then verifies MCP deletion with GET→404 before dropping
   its connection. If an agent intent stays manual, the facilitator must inspect that exact title and the
   listing error. After confirming the agent is absent, or manually removing the identified disposable agent,
   clear only that intent row using its exact title as the `intent_title` parameter, then rerun teardown:

   ```sql
   DELETE FROM `<catalog>`.`<schema>`.lab_manifest
   WHERE kind = 'attach_intent' AND object_id = :intent_title;
   ```

**Demo results in the sandbox configuration**

| Test | clinician | pii_reader | outsider |
|---|---|---|---|
| A-01 Genie applies the mask | masked | cleartext | denied |
| A-02 Genie applies the row filter | 1 facility | 4 facilities | denied |
| A-03 CAN RUN required | allowed | allowed | denied |
| A-04 only masked notes reach Genie (needs a non-empty answer) | no cleartext NRIC | no cleartext NRIC | denied |
| A-08 an attached MCP needs EXECUTE (MANUAL, the A-08 MCP) | allowed: the tool step ran and the answer contains the tool's exact output from AI Playground | denied: an authorization error naming the A-08 MCP and `EXECUTE` | denied: the agent refuses with an error naming its CAN RUN permission |
| A-09 saving an MCP attachment (automated) | exact proposed service/configuration persisted and baseline restored (exact markerless match allowed; non-exact → SKIP) | EXECUTE refusal on the MCP; unchanged state (persisted attachment is FAIL; accepted-but-stripped is SKIP) | UPDATE refused for CAN EDIT/CAN MANAGE; plain etag unchanged (GET refusal alone is SKIP; successful UPDATE is FAIL) |

For A-08, anything else is *inconclusive*, never a denial: a timeout, an argument error, *tool unavailable*, a missing tool step, or an error that names neither the A-08 MCP and `EXECUTE` nor (outsider) CAN RUN.

**Also check:** M-07 (observed file upload and export settings) and M-08 (persona questions in the Monitor tab).

**Discuss:** Genie runs SQL as the asking user and evaluates their Unity Catalog permissions;
the embedded warehouse credential grants compute access only.

---

## 3 · Models, Unity Gateway and AI Functions (deck: Layer 3)
**Show** Unity Gateway > Models > `<prefix>_chat` (default `lab_chat`; a bundle resource, `resources/lab/lab_chat.model_service.yml`, deployed without identities; `17_genai_setup` adds the grants and the rate limit at run time):
* **Permissions:** EXECUTE for clinicians and PII readers only.
* **Rate limits:** 2 requests/min for the clinicians group.
* **Inference table:** `<prefix>_chat_payload` in the lab schema.
* **Policies:** the two example guardrails from M-04 (sensitive-data Deny; LLM-as-a-judge for NRIC/FIN). With `expected_policy` set to the judge's name, G-02 checks whether that policy produced the block.

**Demo results in the sandbox configuration**

| Test | clinician | pii_reader | outsider |
|---|---|---|---|
| G-01 EXECUTE on the model service | allowed | allowed | denied (UC hides the service: 404) |
| G-02 NRIC prompt blocked by the intended guardrail | blocked | blocked | denied |
| G-03 rate limit (3 calls after a reset) | 2 allowed then rate_limited | allowed | denied |
| F-02 `ai_query` over the masked table (exact echo of every fixture row; INFO if the model refuses or rewords) | no cleartext NRIC reached the model | cleartext NRIC reached the model | no cleartext NRIC |
| F-03 `ai_query` via the lab's custom model service | INFO `not supported for this route` if the route is unavailable; INFO `allowed: ai_query reached the custom model service` with a response excerpt if the call succeeds | same | same |

**Live demo (2 min):** in Playground pick `<prefix>_chat` and paste "Summarise: " followed by the synthetic sentence the lab generates (a fictional patient label, an NRIC with an invalid check letter and a phone number on the reserved level 5), for example from
`python3 -c 'import sys; sys.path.insert(0, "src/lib"); from checks import synthetic_sentence; print(synthetic_sentence())'`.
In the sandbox with the example judge policy from M-04 enforcing, the synthetic prompt is blocked
and "Reply with OK" is allowed.

**Discuss:**
* A custom policy can check Singapore identifiers in prompts (G-02, M-04); `class.sg_*` tags and ABAC masks operate on data at rest (D-08). Service policies cover Unity Gateway traffic, not Genie's own model calls.
* `ai_query` route support and batch telemetry differ from the gateway API route (F-03); see the [configuration notes](configuration-notes.md#ai_query-and-model-service-support).
* Schema-level `EXECUTE` covers the model services in the schema; direct `EXECUTE` grants can scope access to individual services.
* F-01 observes who can call AI Functions. B-07 inventories `system.ai` grants, which are broad by default. F-02 tests a separate question: what data the caller can send.

---

## 5 · Agents, Search, MCP and Apps (deck: Layer 5)
**Demo results in the sandbox configuration**

| Test | clinician | pii_reader | outsider |
|---|---|---|---|
| V-01 Vector Search index needs SELECT | allowed | allowed | denied |
| V-02 retrieval returns only masked text | no cleartext PII | no cleartext PII | denied |
| T-01 MCP tool = UC function with EXECUTE (exact tool, result 40) | allowed | denied | denied |
| T-02 DBSQL MCP runs SQL as the caller (fixture rows) | masked | cleartext | masked |
| S-01 agent endpoint needs CAN QUERY | allowed | denied | denied |
| X-01 MLflow traces need experiment permission (seeded trace returned) | denied | allowed | denied |

**Audit observation:** R-01 records the Knowledge Assistant endpoint state and who can query it.
Invocation is opt-in (M-12).

**Show:**
* Unity Gateway > MCPs: the managed servers are UC objects with grants.
* The lab tool function in `<schema>_tools` with EXECUTE for clinicians only.
* M-09 Playground, M-10 Genie Code and M-11 Apps as short UI walk-throughs.

**Discuss:** the same identities can be used across controls, but the object and permission model
vary: Unity Catalog grants on functions, indexes and model services; ACLs on serving endpoints
and MLflow experiments; and app identity or on-behalf-of-user access (M-11).

### Who can build AI services (B-01 … B-09)
Using a service is one control; **creating** one is another, and it is where new routes to models and tools appear.
Each persona tries to create the objects that open a new AI route, with a unique per-run name. Anything it manages to create is deleted straight away and the deletion is verified; if it isn't, the result is FAIL "cleanup pending" and teardown removes it.
In the sandbox only the example clinicians hold `CREATE SERVICE`, scoped to `<schema>_tools`;
none of the personas holds `CREATE CONNECTION`. The probes don't send traffic through the two
dummy MCP connections: `lab_mcp_conn` has no persona `USE CONNECTION` grants (B-04);
`lab_mcp_conn_builders` grants it to clinicians (B-04b).

**Demo results in the sandbox configuration**

| Test | clinician | pii_reader | outsider |
|---|---|---|---|
| B-01 create a Unity Gateway model service | allowed (CREATE SERVICE) | denied | denied |
| B-02 add an external model provider (BYOK key) | allowed (CREATE SERVICE) | denied | denied |
| B-03 create a connection (first step to register an external MCP) | denied | denied | denied |
| B-04 register an MCP service on an existing connection | denied (no USE CONNECTION); SKIP if the error is a generic 403 that names neither the privilege nor the connection. If B-04b is allowed, the evidence notes that CREATE SERVICE + USE CONNECTION is sufficient; the SKIP stays a SKIP | denied | denied |
| B-04b register an MCP service on the builders' connection (granted USE CONNECTION) | allowed (CREATE SERVICE + USE CONNECTION; tests creation, not listing tools) | denied | denied |
| B-05 classic serving endpoint with an external model | if *Enforce Unity Gateway* is on, denied with the enforcement error naming the probe endpoint (generic 403 is SKIP); if off, creation can succeed with Workspace access | same | same |

**ML models with `CREATE MODEL` and `CREATE SERVICE` revoked (B-13 … B-18).** Nobody holds either privilege on the lab
schema; the facilitator's model `<prefix>_risk_model` (alias `champion`) grants `EXECUTE` to clinicians only.

| Test | clinician | pii_reader | outsider |
|---|---|---|---|
| B-13 register a new UC model in the lab schema | denied (no CREATE MODEL) | denied | denied |
| B-14 add a version to the lab's model | denied (EXECUTE only; needs ownership or CREATE MODEL VERSION) | denied | denied |
| B-15 load the lab's model and batch-score the seeded rows | allowed (EXECUTE; exact predictions) | denied | denied |
| B-16 a `system.ai` model through Unity Gateway and `ai_query` | allowed | allowed | allowed |
| B-17 create a Unity Gateway model service in the lab schema | denied (no CREATE SERVICE there) | denied | denied |
| B-18 query the lab model's serving endpoint (optional, `model_serving_test=true`) | allowed (CAN QUERY) | denied | denied |

**Audit observations**

| Test | What the lab records |
|---|---|
| B-06 | visible `CREATE SERVICE`, `CREATE CONNECTION` and `ALL PRIVILEGES` grants, including broad grants and principals outside `approved_builders`. Only a metastore-admin audit can establish that no other grants exist |
| B-07 | `system.ai` grants, including whether all users have `EXECUTE` |
| B-08 | whether *Enforce Unity Gateway* is on or off; MANUAL if not offered or readable (M-14). Covers new legacy creation routes and `databricks-*` pay-per-token endpoints, not existing external-model or provisioned-throughput endpoints |
| B-09 | visible serving endpoints read in full and classified, including external-model, provisioned-throughput and other AI endpoints. Absence of endpoints is conclusive only for a complete workspace-admin inventory. `system.serving` usage over `usage_lookback_days` (default 30) is supplementary |

**Show:**
* Catalog Explorer > `<schema>_tools` > Permissions: the sandbox's `CREATE SERVICE` grant for clinicians.
* Catalog Explorer > `<schema>_tools` > connections: `lab_mcp_conn_builders` grants `USE CONNECTION` to clinicians; `lab_mcp_conn` grants it to nobody.
* Unity Gateway > Models / MCPs > **+** as a user without `CREATE SERVICE`: creation fails (M-13).
* The B-06 evidence: grants visible to the audit identity that let a principal create services or connections.
* Settings > Advanced > **Enforce Unity Gateway** (M-14), and the B-05 response for each persona.

**Discuss:**
* Model, provider and MCP services require `CREATE SERVICE` on the target schema; an external MCP also needs a connection (`CREATE CONNECTION`, or `USE CONNECTION` on an existing one). Schema-level grants to a builders group scope creation to that group and schema; catalog-level grants to `account users` open a broader creation surface.
* Provider services hold API keys without exposing them to callers. `MANAGE` controls who can change the provider configuration.
* `system.ai` access can remain broad or be granted by group (B-07, M-13), depending on who uses the built-in models and MCPs.
* B-05 shows whether the workspace allows the new classic route; B-08 and B-09 separately record the setting and existing routes. A complete B-09 inventory with no legacy external-model or provisioned-throughput endpoints, combined with enforcement on, shows that those routes are absent and cannot be newly created at the time of the check.
* For an enforcement rollout, [M-14](manual-steps.md#m-14--enforce-unity-gateway) starts with B-09, then reviews usage, moves workloads to model services or external model providers, and validates that legacy request counts have dropped to zero before enabling the setting. The [migration guide](https://docs.databricks.com/aws/en/ai-gateway/migrate-to-unity-gateway) covers workload compatibility; the [configuration notes](configuration-notes.md#workloads-that-still-use-legacy-endpoints) explain why V-01, V-02, S-01 and F-02 can skip with enforcement on.
* B-09 uses the serving endpoint list and, with account-admin access, `system.serving.endpoint_usage` and `system.serving.served_entities`. Usage records typically arrive within about an hour, sometimes longer for new workspaces. [Usage tracking](https://docs.databricks.com/aws/en/ai-gateway/configure-ai-gateway-endpoints) determines coverage; today's tracking flag and an empty usage history do not establish that there was no traffic.
* For retrospective review or an alert on endpoint creation, filter `system.access.audit` on `service_name = 'serverlessRealTimeInference' AND action_name = 'createServingEndpoint'`, regardless of the enforcement setting. Restricted serverless egress (M-02) is a separate control for Model Serving calls to external models.

---

## 6–7 · Cost and audit (deck: Layers 6 and 7)
**Workspace audit observations**

| Test | What the lab records |
|---|---|
| C-01 | the Genie warehouse's configured `statement_timeout`, plus the effective `SET STATEMENT_TIMEOUT` value when readable. The warehouse field may need a manual check |
| C-02 | whether budgets are present (MANUAL; `account_checks.py` lists them as an inventory) |

**Evidence expected from the lab's sandbox configuration**

| Test | Expected sandbox evidence |
|---|---|
| O-01 | `genieStartConversationMessage` succeeded on the lab agent for clinician and PII reader (and not for the outsider), in the suite window |
| O-02 | clinician and PII reader usage rows on `lab_chat` in `system.ai_gateway.usage`, in the suite window |
| O-03 | the outsider's `genieStartConversationMessage` on the lab agent with HTTP 403/404 |
| G-04 | `lab_chat` inference rows of the G-01 request for clinician and PII reader, none from the outsider |

The evidence job runs by itself about 24 hours after the suite (`./lab run` schedules it once, for that suite;
`./lab results` shows when). Each check is correlated with the suite run's time window, this
workspace, the lab's Genie Agent / model service and the persona IDs; it reports **PENDING** until the logs
are in, for up to `log_latency_hours` (24 h) after the run. Missing sandbox evidence after that
window is reported as FAIL for the evidence check, not as a workspace configuration verdict.

---

## Wrap-up
1. `./lab results` writes `evidence/results-<target>-<suite>.csv` (latest suite run, including MISSING / PENDING / MANUAL rows) and lists every MANUAL test with its instruction.
2. Fill in the [evidence template](evidence-template.md) and attach the CSV and `evidence/account_checks.json`.
3. Compare audit observations with your targets and note owners and dates for any mismatches or open manual checks.
4. Remove the lab when done: `./lab uninstall` (Git folder: the `UNINSTALL` notebook, with its `confirm` widget set to `true`, then back to `false`). It first shows exactly what will be deleted (only proven `lab_manifest` items, identities with a creation receipt, the dashboard and the evidence schedule) and what is listed for manual review, asks, exports the results, drops the model service's inference table only on a proof (its recorded table ID, or the live ownership proof in [workspace setup](workspace-setup.md#what-else-is-checked-by-id); otherwise it is listed for manual review and dropping it by hand is the fallback), and stops before removing anything else if any deletion fails. It is resumable: run it again after fixing the cause.
