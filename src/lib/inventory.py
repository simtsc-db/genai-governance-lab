"""Configuration inventory: neutral, read-only records of how the workspace and the account are configured.

Inventory checks are INFO rows (no expected value, no PASS / FAIL) in the existing test categories, titled
'<area> (inventory)'. Each check writes one summary row to test_results and its records to test_results_detail:

  scope            account | workspace | metastore | catalog | schema | object
  object_type      what the record describes (setting, oauth_integration, network_policy, genie_agent, ...)
  object_id        the object's name or ID ('' for a scope-wide value)
  api              the read API (or SQL view) the value came from
  key              the setting key or attribute name
  explicit_value   the value set at this scope (JSON), null when nothing is set here or it is unknown
  effective_value  the value that applies (JSON), null when unknown
  inheritance      set_here | inherited | default | null (unknown)
  collection_state observed | empty | partial | denied | not_exposed | not_collected | not_tested
  attributes       further observed facts (JSON)

Unknown stays null: nothing is guessed. Personal data is never recorded: users appear only as their type ('user'),
platform groups by name, service principals by application ID. Free text that can carry names is withheld: object
and group names users choose are stored as a stable short hash (name_ref / name_hash), hosts as a class, Genie
folders as a class, error messages not at all (class and code only); settings holding recipients or free text keep
only whether a value is set. Values and attributes also pass the backstop checks.redact (e-mails, /Users/, secrets).

Workspace checks run in the audit job (notebook, the caller's credentials). Account checks need an account login and
run only from the shell (`./lab run --account-profile <profile>`); without it they are recorded as not_collected.
Every read is a GET or a SELECT: the collectors below never change anything.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from checks import error_info, redact

DETAIL_TABLE = "test_results_detail"
DETAIL_COLS = ["run_id", "test_id", "seq", "scope", "object_type", "object_id", "api", "key", "explicit_value",
               "effective_value", "inheritance", "collection_state", "attributes", "collected_by", "ts"]
DETAIL_TABLE_COLS = ("run_id STRING, test_id STRING, seq INT, scope STRING, object_type STRING, object_id STRING, "
                     "api STRING, key STRING, explicit_value STRING, effective_value STRING, inheritance STRING, "
                     "collection_state STRING, attributes STRING, collected_by STRING, ts TIMESTAMP")
DETAIL_CAP = 2000                       # detail rows per check; the summary row says when a check was truncated
# partial: some reads succeeded and some didn't, or a listing stopped at the time limit (counts are lower bounds)
STATES = ("observed", "empty", "partial", "denied", "not_exposed", "not_collected", "not_tested")
FAILED = ("denied", "not_exposed", "not_collected")
LIST_SECONDS = 900                      # one overall time limit for following page tokens, per collector run
ACCOUNT_NOTE = "run from the shell with an account profile: ./lab run --account-profile <profile>"
MAX_THREADS = 8

# The checks. Workspace checks: the audit job. Account checks: the shell runner with an account profile.
WORKSPACE_CHECKS = ("P-09", "P-12", "P-13", "P-16", "A-06", "A-07", "G-05", "T-03", "T-04", "T-05", "T-06",
                    "B-10", "B-11", "B-12", "S-02", "S-03", "V-03", "R-02", "C-03", "O-04")
ACCOUNT_CHECKS = ("P-10", "P-11", "P-14", "P-15", "C-04")
INVENTORY_CHECKS = WORKSPACE_CHECKS + ACCOUNT_CHECKS

# The AI-assistant integrations the account setting ai_assistant_oauth_apps covers, and words in an integration's
# name or redirect host that suggest an AI assistant or MCP client (a flag for review, not a finding).
AI_ASSISTANT_SETTING = "ai_assistant_oauth_apps"
AI_ASSISTANT_APPS = ("claude", "claude code", "chatgpt", "codex", "cursor")
AI_HINTS = ("claude", "cursor", "chatgpt", "openai", "codex", "copilot", "mcp", "gemini", "windsurf")
SYSTEM_TABLES = ("system.access.audit", "system.ai_gateway.usage", "system.billing.usage")
BLOCK_DEFAULT_TAG = "system.block_default_access"
BUILDER_PRIVS = ("CREATE_CATALOG", "CREATE_SCHEMA", "CREATE_SERVICE", "CREATE_CONNECTION", "CREATE_FUNCTION",
                 "MANAGE", "ALL_PRIVILEGES")
EVERYONE = ("account users", "users")
GENIE_SETTING_RE = re.compile(r"genie|databricks_one|dbone", re.I)
MCP_SETTING_RE = re.compile(r"mcp", re.I)
# Names the platform gives its own objects and groups: stored as they are. Every other object or group name (users
# choose them, and they can carry personal names) is stored as a stable short hash (name_ref).
PLATFORM_PREFIXES = ("system.", "samples.", "databricks-", "__databricks")
PLATFORM_NAMES = frozenset(("system", "samples", "hive_metastore", "account users", "users", "admins"))
DATABRICKS_DOMAINS = ("databricks.com", "databricks.net", "databricksapps.com")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


# --------------------------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------------------------
def jv(v):
    """A value as JSON text; None stays None (unknown is never turned into a value)."""
    return None if v is None else json.dumps(v, default=str, sort_keys=True)


def name_hash(name) -> str | None:
    """A stable short hash of a free-text name (the same name gives the same hash in every run); None stays None."""
    if name in (None, ""):
        return None
    return "h:" + hashlib.sha256(str(name).encode("utf-8")).hexdigest()[:12]


def name_ref(name) -> str | None:
    """An object or group name as stored: platform names as they are, anything users name as name_hash."""
    n = str(name or "")
    if not n:
        return None
    if n.lower() in PLATFORM_NAMES or n.startswith(PLATFORM_PREFIXES) or _UUID_RE.fullmatch(n):
        return n
    return name_hash(n)


def record(scope, object_type, object_id="", api="", key="", explicit=None, effective=None, inheritance=None,
           state="observed", attrs=None) -> dict:
    """One record. Names users choose are withheld by the collectors (name_ref / name_hash); the values and the
    attributes also pass the backstop sanitizer (checks.redact: e-mails, /Users/ paths, secrets). Scope, object type,
    object ID, API and key are platform identifiers or already withheld and are stored as they are."""
    if state not in STATES:
        raise ValueError(f"unknown collection_state {state!r}")
    return {"scope": scope, "object_type": object_type, "object_id": str(object_id or ""), "api": api, "key": key,
            "explicit_value": jv(redact(explicit)), "effective_value": jv(redact(effective)),
            "inheritance": inheritance, "collection_state": state, "attributes": jv(redact(attrs or None))}


def error_state(e) -> str:
    """denied | not_exposed | not_collected from a read error (status code first, then the message)."""
    code = getattr(getattr(e, "response", None), "status_code", None)
    name = type(e).__name__
    msg = str(e).lower()
    if code in (401, 403) or name in ("PermissionDenied", "Unauthenticated") or any(
            k in msg for k in ("permission", "not authorized", "forbidden", "access denied", "only admins",
                               "insufficient privileges")) or re.search(r"does not have \w*\s*(privilege|access)", msg):
        return "denied"
    if code in (404, 501) or name in ("NotFound", "ResourceDoesNotExist", "NotImplemented", "FeatureDisabled") or any(
            k in msg for k in ("no api found", "not found", "does not exist", "not enabled", "is disabled",
                               "not supported", "feature_disabled", "not available", "wrapper defined")):
        return "not_exposed"
    return "not_collected"


def failed_record(scope, object_type, e, api="", key="", object_id="") -> dict:
    return record(scope, object_type, object_id, api, key, state=error_state(e), attrs={"error": error_info(e)})


def principal_ref(name=None, kind=None) -> dict:
    """A principal without personal data: users as {'type': 'user'}, service principals by application ID, groups by
    name (platform groups) or name hash. kind: user | group | service_principal when the API says so; else inferred
    ('@' = user, UUID = SP)."""
    n = str(name or "")
    k = kind or ("user" if "@" in n else "service_principal" if _UUID_RE.fullmatch(n) else "group" if n else None)
    if k == "user":
        return {"type": "user"}
    if k is None:
        return {"type": None}
    return {"type": k, "name": n if k == "service_principal" else name_ref(n)}


def acl_summary(acl: dict | None) -> list:
    """Permissions API access_control_list -> [{type, name?, level, inherited}] (users anonymized)."""
    out = []
    for a in (acl or {}).get("access_control_list") or []:
        if a.get("user_name"):
            who = principal_ref(kind="user")
        elif a.get("service_principal_name"):
            who = principal_ref(a["service_principal_name"], "service_principal")
        else:
            who = principal_ref(a.get("group_name"), "group")
        for p in a.get("all_permissions") or [{}]:
            out.append({**who, "level": p.get("permission_level"), "inherited": p.get("inherited")})
    return out


def grants_summary(assignments: list | None) -> list:
    """Unity Catalog privilege_assignments -> [{type, name?, privilege, inherited_from}] (users anonymized)."""
    out = []
    for a in assignments or []:
        who = principal_ref(a.get("principal"))
        for p in a.get("privileges") or []:
            if isinstance(p, str):
                out.append({**who, "privilege": p, "inherited_from": None})
            else:
                src = (f"{p.get('inherited_from_type')}:{name_ref(p.get('inherited_from_name'))}"
                       if p.get("inherited_from_type") else None)
                out.append({**who, "privilege": p.get("privilege"), "inherited_from": src})
    return out


def _unwrap(v):
    if isinstance(v, dict) and set(v) == {"value"}:
        return v["value"]
    return v


def setting_values(resp: dict | None) -> tuple:
    """(explicit, effective, inheritance) from a settings v2 response. The response has the value set at this scope
    (e.g. boolean_val) and the value that applies (effective_boolean_val); a missing explicit value means none is set
    here (default or a higher scope's value)."""
    explicit, effective = None, None
    for k, v in (resp or {}).items():
        if k in ("name", "etag", "setting_name"):
            continue
        if k.startswith("effective_"):
            effective = _unwrap(v)
        elif explicit is None:
            explicit = _unwrap(v)
    if explicit is not None:
        inh = "set_here"
    elif effective is not None:
        inh = "default"
    else:
        inh = None
    return explicit, effective, inh


def host_class(url: str) -> str:
    """loopback | databricks | other | custom_scheme | invalid: the class of a URL's host, never the host itself."""
    try:
        u = urlparse(str(url or ""))
    except ValueError:
        return "invalid"
    host = (u.hostname or "").lower()
    if u.scheme in ("http", "https"):
        if host in ("localhost", "::1") or host.startswith("127.") or host == "0.0.0.0":
            return "loopback"
        if any(host == d or host.endswith("." + d) for d in DATABRICKS_DOMAINS):
            return "databricks"
        return "other" if host else "invalid"
    return "custom_scheme" if u.scheme else "invalid"


def _host(url: str) -> str:
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def ai_hints(*texts) -> list:
    low = " ".join(str(t or "").lower() for t in texts)
    return sorted({h for h in AI_HINTS if h in low})


def ai_assistant_app(name: str) -> str | None:
    """The covered AI-assistant integration a published integration is (exact name, case-insensitive), else None."""
    n = str(name or "").strip().lower()
    return n if n in AI_ASSISTANT_APPS else None


def integration_record(it: dict, published: bool, assistant_setting) -> dict:
    """One OAuth app connection. Published integrations keep their (platform) name; a custom integration's name is
    withheld (a stable hash), its AI-assistant / MCP hints are taken from the name and redirect hosts first. Redirect
    URLs are kept only as host classes."""
    pol = it.get("token_access_policy") or {}
    redirects = it.get("redirect_urls") or []
    scopes = it.get("scopes")
    name = it.get("name") or ""
    covered = ai_assistant_app(name) if published else None
    hints = ai_hints(name, *[_host(u) for u in redirects])
    attrs = {
        "kind": "published" if published else "custom",
        "ai_assistant_integration": covered,
        "ai_assistant_setting": assistant_setting if covered else None,
        "scopes": scopes, "all_apis": None if scopes is None else "all-apis" in scopes,
        "user_authorized_scopes": it.get("user_authorized_scopes"),
        "confidential": it.get("confidential"),
        "redirect_host_classes": sorted({host_class(u) for u in redirects}) if redirects else
        ([] if not published else None),
        "access_token_ttl_min": pol.get("access_token_ttl_in_minutes"),
        "refresh_token_ttl_min": pol.get("refresh_token_ttl_in_minutes"),
        "single_use_refresh_tokens": pol.get("enable_single_use_refresh_tokens"),
        "created": it.get("create_time"),
        "ai_or_mcp_hints": hints,
    }
    return record("account", "oauth_integration", it.get("integration_id") or it.get("app_id") or it.get("client_id"),
                  "published-app-integrations" if published else "custom-app-integrations",
                  name if published else name_hash(name), attrs=attrs)


def endpoint_type(ep: dict) -> str:
    """external_model | provisioned_throughput | foundation_model | agent | custom_model | other."""
    cfg = (ep or {}).get("config") or {}
    ents = cfg.get("served_entities") or cfg.get("served_models") or []
    if any(e.get("external_model") for e in ents):
        return "external_model"
    if any(any(e.get(k) is not None for k in ("min_provisioned_throughput", "max_provisioned_throughput",
                                              "provisioned_model_units")) for e in ents):
        return "provisioned_throughput"
    if "agent" in str(ep.get("task") or "").lower():
        return "agent"
    if any(e.get("foundation_model") for e in ents) or str(ep.get("name") or "").startswith("databricks-"):
        return "foundation_model"
    return "custom_model" if ents else "other"


def folder_class(path) -> str | None:
    """user | shared | repos | other: where a workspace object lives, never the folder names."""
    p = str(path or "")
    if not p:
        return None
    if "/Users/" in p or p.startswith("/Users"):
        return "user"
    if "/Shared" in p:
        return "shared"
    return "repos" if "/Repos" in p else "other"


def scalar_ref(v):
    """A configuration value as stored: booleans, numbers and UPPER_CASE enum values as they are, other text hashed."""
    if v is None or isinstance(v, (bool, int, float)):
        return v
    t = str(v)
    return t if re.fullmatch(r"[A-Z0-9_]{1,64}", t) else name_hash(t)


def find_keys(obj, pattern: re.Pattern, path: str = "", out=None, limit: int = 50) -> dict:
    """{json path: value} of every key matching `pattern` in a nested structure (scalar values only, as scalar_ref)."""
    out = {} if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else str(k)
            if pattern.search(str(k)) and not isinstance(v, (dict, list)):
                out[p] = scalar_ref(v)
            find_keys(v, pattern, p, out, limit)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:200]):
            find_keys(v, pattern, f"{path}[{i}]", out, limit)
    return out


def system_table_state(metadata_error, query_error, rows) -> tuple:
    """(collection_state, observed) for a system table: metadata visible / query denied / empty / rows."""
    if metadata_error is not None:
        st = error_state(metadata_error)
        return st, {"metadata": "denied" if st == "denied" else "not visible", "query": "not tested"}
    if query_error is not None:
        st = error_state(query_error)
        return ("denied" if st == "denied" else "not_collected"), {"metadata": "visible",
                                                                   "query": "denied" if st == "denied" else "error"}
    if not rows:
        return "empty", {"metadata": "visible", "query": "allowed", "rows": "none"}
    return "observed", {"metadata": "visible", "query": "allowed", "rows": "at least one"}


def check_state(records: list) -> str:
    """The check's collection_state: empty only if every read succeeded and returned nothing; observed if every read
    succeeded; the failure state if every read failed the same way; anything mixed is partial."""
    st = {r["collection_state"] for r in records} or {"empty"}
    if st == {"empty"}:
        return "empty"
    if st <= {"observed", "empty"}:
        return "observed"
    if len(st) == 1 and st <= set(FAILED):
        return next(iter(st))
    return "partial"


def summary(test_id: str, records: list, cap: int = DETAIL_CAP, headline: str = "", collected_by: str = "") -> tuple:
    """(observed text, evidence) of a check's summary row."""
    counts = {}
    for r in records:
        counts[r["collection_state"]] = counts.get(r["collection_state"], 0) + 1
    state = check_state(records)
    truncated = len(records) > cap or any(r["object_type"] == "listing" for r in records)
    parts = ", ".join(f"{k} {counts[k]}" for k in STATES if counts.get(k))
    text = (f"inventory {state}: {len(records)} record(s) ({parts or 'none'})" + (f"; {headline}" if headline else "")
            + (f"; detail capped at {cap} rows" if len(records) > cap else "")
            + ("; a listing stopped at the time limit (counts are lower bounds)"
               if any(r["object_type"] == "listing" for r in records) else "") + f"; detail rows in {DETAIL_TABLE}")
    return redact(text), {"inventory": True, "collection_state": state, "records": len(records), "states": counts,
                          "truncated": truncated, "detail_rows": min(len(records), cap), "cap": cap,
                          "collected_by": collected_by}


def detail_rows(run_id: str, test_id: str, records: list, collected_by: str, cap: int = DETAIL_CAP, ts=None) -> list:
    ts = ts or _dt.datetime.now(_dt.timezone.utc)
    return [{"run_id": run_id, "test_id": test_id, "seq": i, **{k: r.get(k) for k in DETAIL_COLS[3:13]},
             "collected_by": collected_by, "ts": ts} for i, r in enumerate(records[:cap])]


def not_collected_records(test_id: str, why: str = ACCOUNT_NOTE) -> list:
    return [record("account", "account_inventory", "", "", test_id, state="not_collected", attrs={"reason": why})]


# --------------------------------------------------------------------------------------------
# Read-only access
# --------------------------------------------------------------------------------------------
class ReadOnly:
    """GET-only access to a Databricks REST API (an SDK api_client). There is no other method: nothing can change."""

    def __init__(self, api_client, seconds: float = LIST_SECONDS, clock=time.monotonic):
        self._api, self._clock = api_client, clock
        self._deadline = clock() + seconds
        self.incomplete = []                # (path, pages read) of every listing stopped at the time limit

    def get(self, path: str, query: dict | None = None):
        return self._api.do("GET", path, query=query) or {}

    def pages(self, path: str, key: str, query: dict | None = None) -> list:
        """Every page (next_page_token to the end); at the overall time limit the listing stops and is recorded in
        `incomplete` (the check becomes partial)."""
        out, q, n = [], dict(query or {}), 0
        while True:
            r = self.get(path, q)
            n += 1
            out += r.get(key) or []
            if not r.get("next_page_token"):
                return out
            if self._clock() > self._deadline:
                self.incomplete.append((path, n))
                return out
            q["page_token"] = r["next_page_token"]


def parallel(fn, items, threads: int = MAX_THREADS) -> list:
    with ThreadPoolExecutor(max_workers=threads) as ex:
        return list(ex.map(fn, items))


def _try(fn):
    try:
        return fn(), None
    except Exception as e:  # noqa: BLE001 - every read error becomes a collection state
        return None, e


SENSITIVE_SETTING_RE = re.compile(r"recipient|e-?mail|user|principal|member|owner|contact|people|person|label|"
                                  r"message|comment|text|webhook", re.I)
SENSITIVE_TYPES = ("string_val", "email", "permission", "label")


def setting_type(meta: dict) -> str | None:
    try:
        t = json.loads(meta.get("type") or "{}")
    except (TypeError, ValueError):
        return None
    return next(iter(t), None) if isinstance(t, dict) else None


def withheld(v):
    """What is kept of a value that may name people or hold free text: whether it is set and how many entries."""
    if v is None:
        return None
    if isinstance(v, bool) or isinstance(v, (int, float)):
        return v
    items = next((x for x in (v.values() if isinstance(v, dict) else [v]) if isinstance(x, list)), None)
    return {"set": v not in ("", {}, []), "entries": len(items) if items is not None else (1 if v else 0),
            "value": "withheld"}


def run_check(tid: str, fn, reader: ReadOnly, scope: str) -> tuple:
    """(records, headline) of one check. A listing stopped at the time limit adds a partial 'listing' record and
    makes the check's counts partial; a failing collector becomes one not_collected record."""
    before = len(reader.incomplete)
    try:
        recs, head = fn()
    except Exception as e:  # noqa: BLE001 - recorded, never fatal for the other checks
        return [record(scope, "collector", "", "", tid, state="not_collected", attrs={"error": error_info(e)})], \
            "collector failed"
    cut = reader.incomplete[before:]
    if cut:
        recs = [{**r, "collection_state": "partial"} if r["key"] in ("count", "counts") else r for r in recs]
        recs += [record(scope, "listing", "", path, "pages", state="partial",
                        attrs={"pages_read": n, "reason": "stopped at the time limit"}) for path, n in cut]
    return recs, head


def _settings_records(scope: str, api: str, meta: list, get_one) -> list:
    def one(m):
        name = m.get("name")
        v, e = _try(lambda: get_one(name))
        typ = setting_type(m)
        sensitive = typ in SENSITIVE_TYPES or bool(SENSITIVE_SETTING_RE.search(f"{name} {m.get('display_name')}"))
        attrs = {"display_name": m.get("display_name"), "preview_phase": m.get("preview_phase"), "type": typ}
        if e is not None:
            return record(scope, "setting", "", api, name, state=error_state(e), attrs={**attrs, "error": error_info(e)})
        ex, ef, inh = setting_values(v)
        if sensitive:
            ex, ef = withheld(ex), withheld(ef)
        return record(scope, "setting", "", api, name, ex, ef, inh, "observed", attrs)
    return parallel(one, sorted(meta, key=lambda m: m.get("name") or ""))


# --------------------------------------------------------------------------------------------
# Workspace collectors (audit notebook; the caller's credentials). ctx: w, sql (callable -> list of dicts), ws_id.
# --------------------------------------------------------------------------------------------
class WorkspaceInventory:
    def __init__(self, w, sql, ws_id: str, warehouse_id: str = ""):
        self.w, self.sql, self.ws_id, self.warehouse_id = w, sql, str(ws_id), warehouse_id
        self.r = ReadOnly(w.api_client)
        self._settings = None

    # P-09 every workspace setting of settings v2 (the full metadata list)
    def settings(self) -> list:
        if self._settings is None:
            meta, e = _try(lambda: [m.as_dict() for m in self.w.workspace_settings_v2.list_workspace_settings_metadata()])
            if e is not None:
                self._settings = [failed_record("workspace", "setting", e, "workspace-settings-v2")]
            elif not meta:
                self._settings = [record("workspace", "setting", "", "workspace-settings-v2", state="empty")]
            else:
                self._settings = _settings_records(
                    "workspace", "workspace-settings-v2", meta,
                    lambda n: self.w.workspace_settings_v2.get_public_workspace_setting(n).as_dict())
        return self._settings

    def p09(self):
        return self.settings(), f"{len(self.settings())} workspace setting(s) listed in settings metadata"

    def _subset(self, rx):
        """The settings whose key matches; a failed settings listing is passed on, never reported as empty."""
        return [r for r in self.settings() if (r["key"] and rx.search(r["key"])) or
                (not r["key"] and r["collection_state"] != "empty")]

    # P-12 personal access tokens and token policy
    def p12(self):
        out = []
        conf, e = _try(lambda: self.w.workspace_conf.get_status(keys="enableTokensConfig,maxTokenLifetimeDays"))
        if e is not None:
            out.append(failed_record("workspace", "workspace_conf", e, "workspace-conf", "enableTokensConfig"))
        else:
            for k in ("enableTokensConfig", "maxTokenLifetimeDays"):
                v = (conf or {}).get(k)
                # workspace-conf returns the value in force; it doesn't say whether it was set or is the default
                out.append(record("workspace", "workspace_conf", "", "workspace-conf", k, None,
                                  v if v not in ("", None) else None, None,
                                  "observed" if v not in ("", None) else "empty"))
        acl, e = _try(lambda: self.r.get("/api/2.0/permissions/authorization/tokens"))
        out.append(failed_record("workspace", "token_permissions", e, "permissions/authorization/tokens")
                   if e is not None else record("workspace", "token_permissions", "tokens",
                                                "permissions/authorization/tokens", "access_control_list",
                                                state="observed" if acl_summary(acl) else "empty",
                                                attrs={"acl": acl_summary(acl)}))
        toks, e = _try(lambda: self.r.get("/api/2.0/token-management/tokens").get("token_infos") or [])
        if e is not None:
            out.append(failed_record("workspace", "tokens", e, "token-management/tokens"))
        else:
            now_ms = _dt.datetime.now(_dt.timezone.utc).timestamp() * 1000
            no_exp = sum(1 for t in toks if t.get("expiry_time") in (None, -1, 0))
            active = [t for t in toks if t.get("expiry_time") not in (None, -1, 0) and t["expiry_time"] > now_ms]
            days = [round((t["expiry_time"] - now_ms) / (24 * 3600 * 1000)) for t in active]
            out.append(record("workspace", "tokens", "", "token-management/tokens", "count", effective=len(toks),
                              state="observed" if toks else "empty",
                              attrs={"without_expiry": no_exp, "with_expiry": len(active),
                                     "longest_remaining_days": max(days) if days else None}))
        return out, f"{len(out)} token setting(s) and counts"

    # P-13 IP access lists, Compliance Security Profile, Enhanced Security Monitoring
    def p13(self):
        out = []
        conf, e = _try(lambda: self.w.workspace_conf.get_status(keys="enableIpAccessLists"))
        if e is not None:
            out.append(failed_record("workspace", "workspace_conf", e, "workspace-conf", "enableIpAccessLists"))
        else:
            v = (conf or {}).get("enableIpAccessLists")
            out.append(record("workspace", "workspace_conf", "", "workspace-conf", "enableIpAccessLists",
                              None, v or None, None, "observed" if v else "empty"))
        lists, e = _try(lambda: [x.as_dict() for x in self.w.ip_access_lists.list()])
        if e is not None:
            out.append(failed_record("workspace", "ip_access_list", e, "ip-access-lists"))
        elif not lists:
            out.append(record("workspace", "ip_access_list", "", "ip-access-lists", state="empty"))
        for x in lists or []:
            out.append(record("workspace", "ip_access_list", x.get("list_id"), "ip-access-lists", name_hash(x.get("label")),
                              effective=x.get("enabled"), attrs={"list_type": x.get("list_type"),
                                                                 "address_count": x.get("address_count")}))
        for key, fn in (("compliance_security_profile", lambda: self.w.settings.compliance_security_profile.get()),
                        ("enhanced_security_monitoring", lambda: self.w.settings.enhanced_security_monitoring.get())):
            v, e = _try(lambda f=fn: f().as_dict())
            if e is not None:
                out.append(failed_record("workspace", "setting", e, "settings", key))
                continue
            inner = next((vv for kk, vv in (v or {}).items() if isinstance(vv, dict)), {})
            out.append(record("workspace", "setting", "", "settings", key, effective=inner.get("is_enabled"),
                              attrs={k: vv for k, vv in inner.items() if k != "is_enabled"}))
        return out, f"{sum(1 for r in out if r['object_type'] == 'ip_access_list' and r['object_id'])} IP access list(s)"

    # P-16 metastore and region
    def p16(self):
        s, e = _try(lambda: self.w.metastores.summary().as_dict())
        if e is not None:
            return [failed_record("metastore", "metastore", e, "metastore-summary")], "metastore not readable"
        out = [record("metastore", "metastore", s.get("metastore_id"), "metastore-summary", k, effective=s.get(k))
               for k in ("region", "cloud", "privilege_model_version", "delta_sharing_scope",
                         "delta_sharing_recipient_token_lifetime_in_seconds", "external_access_enabled")
               if k in s]
        out.append(record("metastore", "metastore", s.get("metastore_id"), "metastore-summary", "owner",
                          attrs={"owner": principal_ref(s.get("owner"))}))
        a, e = _try(lambda: self.r.get("/api/2.1/unity-catalog/current-metastore-assignment"))
        out.append(failed_record("workspace", "metastore_assignment", e, "current-metastore-assignment")
                   if e is not None else record("workspace", "metastore_assignment", self.ws_id,
                                                "current-metastore-assignment", "default_catalog_name",
                                                effective=name_ref((a or {}).get("default_catalog_name"))))
        return out, f"region {s.get('region')}, cloud {s.get('cloud')}"

    # A-06 Genie One and Genie settings (the workspace settings whose key names Genie or Databricks One)
    def a06(self):
        recs = self._subset(GENIE_SETTING_RE)
        return recs or [record("workspace", "setting", "", "workspace-settings-v2", state="empty")], \
            f"{len(recs)} Genie / Databricks One setting(s)"

    # A-07 Genie Agents: sources, mode fields, sharing ACLs
    def a07(self):
        spaces, e = _try(lambda: self.r.pages("/api/2.0/genie/spaces", "spaces"))
        if e is not None:
            return [failed_record("workspace", "genie_agent", e, "genie/spaces")], "Genie Agents not listable"
        if not spaces:
            return [record("workspace", "genie_agent", "", "genie/spaces", state="empty")], "no Genie Agents"

        def one(sp):
            sid = sp.get("space_id")
            full, e1 = _try(lambda: self.r.get(f"/api/2.0/genie/spaces/{sid}", {"include_serialized_space": "true"}))
            acl, e2 = _try(lambda: self.r.get(f"/api/2.0/permissions/genie/{sid}"))
            ser = {}
            if full and full.get("serialized_space"):
                try:
                    ser = json.loads(full["serialized_space"])
                except (TypeError, ValueError):
                    ser = {}
            ds = (ser.get("data_sources") or {})
            sources = {k: [name_ref(x.get("identifier") or x.get("name")) for x in (v or []) if isinstance(x, dict)][:100]
                       for k, v in ds.items() if isinstance(v, list)}
            modes = find_keys(ser, re.compile(r"mode", re.I)) if ser else None
            attrs = {"title_hash": name_hash(sp.get("title")), "description_hash": name_hash(sp.get("description")),
                     "warehouse_id": sp.get("warehouse_id"),
                     "parent_folder": folder_class((full or {}).get("parent_path")) if full else None,
                     "sources": sources if full else None,
                     "source_count": sum(len(v) for v in sources.values()) if full else None,
                     "mode_fields": modes or None,
                     "mode_fields_state": None if not full else ("observed" if modes else "not_exposed"),
                     "acl": acl_summary(acl) if e2 is None else None,
                     "acl_state": "observed" if e2 is None else error_state(e2),
                     "errors": [error_info(x) for x in (e1, e2) if x is not None] or None}
            st = "observed" if e1 is None and e2 is None else (error_state(e1 or e2))
            return record("workspace", "genie_agent", sid, "genie/spaces", "configuration", state=st, attrs=attrs)
        return parallel(one, spaces), f"{len(spaces)} Genie Agent(s)"

    # G-05 Unity Gateway model and model provider services: routing, limits, logging, policies, grants
    def g05(self):
        out = []
        for kind, path, key, sec in (("model_service", "/api/2.1/unity-catalog/model-services", "model_services",
                                      "model_service"),
                                     ("model_provider_service", "/api/2.1/unity-catalog/model-provider-services",
                                      "model_provider_services", "model_provider_service")):
            items, e = _try(lambda p=path, k=key: self.r.pages(p, k, {"view": "FULL"} if k == "model_services" else None))
            if e is not None:
                out.append(failed_record("metastore", kind, e, path.rsplit("/", 1)[-1]))
                continue
            if not items:
                out.append(record("metastore", kind, "", path.rsplit("/", 1)[-1], state="empty"))
                continue

            def one(s, kind=kind, sec=sec):
                full = str(s.get("name") or "").split("/", 1)[-1]
                cfg = s.get("config") or {}
                eff, e2 = _try(lambda: self.r.get(f"/api/2.1/unity-catalog/effective-permissions/{sec}/{full}"))
                direct, e3 = _try(lambda: self.r.get(f"/api/2.1/unity-catalog/permissions/{sec}/{full}"))
                dests = ((cfg.get("routing") or {}).get("destinations")) or []
                attrs = {"destinations": [{"type": d.get("destination_type"), "name": name_ref(d.get("name")),
                                           "traffic_percentage": d.get("traffic_percentage")} for d in dests][:20],
                         "limits": find_keys(cfg, re.compile(r"limit|rate|budget|quota", re.I)) or None,
                         "logging": find_keys(cfg, re.compile(r"log|inference|usage|track|payload", re.I)) or None,
                         "policies": find_keys(cfg, re.compile(r"polic|guardrail|filter|pii|safety", re.I)) or None,
                         "config_keys": sorted(cfg), "owner": principal_ref(s.get("effective_owner") or s.get("owner")),
                         "grants_direct": grants_summary((direct or {}).get("privilege_assignments"))
                         if e3 is None else None,
                         "grants_effective": grants_summary((eff or {}).get("privilege_assignments"))
                         if e2 is None else None,
                         "grants_state": "observed" if e2 is None else error_state(e2)}
                return record("metastore", kind, name_ref(full), path.rsplit("/", 1)[-1], "configuration", attrs=attrs)
            out += parallel(one, items)
        n = sum(1 for r in out if r["object_id"])
        return out, f"{n} Unity Gateway model / provider service(s)"

    # T-03 MCP settings
    def t03(self):
        recs = self._subset(MCP_SETTING_RE)
        return recs or [record("workspace", "setting", "", "workspace-settings-v2", state="empty")], \
            f"{len(recs)} MCP setting(s)"

    # T-04 MCP services: source, tool selection where exposed, grants
    def t04(self):
        items, e = _try(lambda: self.r.pages("/api/2.1/unity-catalog/mcp-services", "mcp_services"))
        if e is not None:
            return [failed_record("metastore", "mcp_service", e, "mcp-services")], "MCP services not listable"
        if not items:
            return [record("metastore", "mcp_service", "", "mcp-services", state="empty")], "no MCP services"

        def one(s):
            full = str(s.get("name") or "").split("/", 1)[-1]
            got, e1 = _try(lambda: self.r.get(f"/api/2.1/unity-catalog/{s.get('name')}"))
            cfg = (got or s).get("config") or {}
            src = cfg.get("source_connection") or {}
            eff, e2 = _try(lambda: self.r.get(f"/api/2.1/unity-catalog/effective-permissions/mcp_service/{full}"))
            tools = find_keys(cfg, re.compile(r"tool", re.I))
            attrs = {"source_type": next((k for k in cfg if k.startswith("source")), None) or (sorted(cfg) or [None])[0],
                     "connection": name_ref(str(src.get("name") or "").split("/", 1)[-1]),
                     "connection_type": src.get("connection_type"), "securable_kind": src.get("securable_kind"),
                     "url_host_class": host_class(src.get("url")) if src.get("url") else None,
                     "oauth_scopes": src.get("oauth_scopes"),
                     "tool_selection": tools or None, "tool_selection_state": "observed" if tools else "not_exposed",
                     "owner": principal_ref(s.get("effective_owner")),
                     "grants_effective": grants_summary((eff or {}).get("privilege_assignments")) if e2 is None
                     else None, "grants_state": "observed" if e2 is None else error_state(e2),
                     "error": error_info(e1) if e1 is not None else None}
            return record("metastore", "mcp_service", name_ref(full), "mcp-services", "configuration", attrs=attrs)
        return parallel(one, items), f"{len(items)} MCP service(s)"

    # T-05 Unity Catalog connections (the connector settings are in P-09)
    def t05(self):
        out = []
        conns, e = _try(lambda: self.r.pages("/api/2.1/unity-catalog/connections", "connections"))
        if e is not None:
            out.append(failed_record("metastore", "connection", e, "connections"))
        elif not conns:
            out.append(record("metastore", "connection", "", "connections", state="empty"))
        for c in conns or []:
            opts = c.get("options") or {}
            url = opts.get("host") or opts.get("url") or c.get("url")
            out.append(record("metastore", "connection", name_ref(c.get("full_name") or c.get("name")), "connections",
                              "configuration", attrs={
                                  "connection_type": c.get("connection_type"),
                                  "securable_kind": c.get("securable_kind"), "read_only": c.get("read_only"),
                                  "host_class": host_class(url if "://" in str(url or "") else f"https://{url}")
                                  if url else None,
                                  "option_keys": sorted(k for k in opts if not re.search(
                                      r"secret|password|token|key", k, re.I)),
                                  "owner": principal_ref(c.get("owner"))}))
        return out, f"{len(conns or [])} connection(s)"

    def _schemas(self, cap: int = 300) -> tuple:
        rows, e = _try(lambda: self.sql(
            "SELECT catalog_name, schema_name FROM system.information_schema.schemata "
            f"WHERE schema_name <> 'information_schema' ORDER BY catalog_name, schema_name LIMIT {cap + 1}"))
        if e is not None:
            return None, e
        return rows, None

    # T-06 agent skills (Unity Catalog skills per schema)
    def t06(self, cap: int = 300):
        schemas, e = self._schemas(cap)
        if e is not None:
            return [failed_record("schema", "skill", e, "skills")], "schemas not listable"
        out, truncated = [], len(schemas) > cap

        def one(s):
            parent = f"schemas/{s['catalog_name']}.{s['schema_name']}"
            items, e1 = _try(lambda: self.r.pages("/api/2.1/unity-catalog/skills", "skills", {"parent": parent}))
            if e1 is not None:
                return [], e1
            return [record("schema", "skill", name_ref(str(x.get("name") or "").split("/", 1)[-1]), "skills", "configuration",
                           attrs={"owner": principal_ref(x.get("effective_owner") or x.get("owner")),
                                  "keys": sorted(x)}) for x in items], None
        failed, ok_empty = {}, 0
        for recs, err in parallel(one, schemas[:cap]):
            out += recs
            if err is not None:
                failed.setdefault(error_state(err), []).append(err)
            elif not recs:
                ok_empty += 1
        if ok_empty and failed and not out:              # read without skills, next to schemas that failed
            out.append(record("schema", "skill", "", "skills", state="empty", attrs={"schemas_checked": ok_empty}))
        # a schema whose skills couldn't be read is never counted as having none
        for st, errs in sorted(failed.items()):
            out.append(record("schema", "skill", "", "skills", "schemas", state=st,
                              attrs={"schemas": len(errs), "error": error_info(errs[0])}))
        if not out:
            out.append(record("schema", "skill", "", "skills", state="empty",
                              attrs={"schemas_checked": min(len(schemas), cap)}))
        if truncated:
            out.append(record("schema", "skill", "", "skills", "schemas_not_checked", state="not_tested",
                              attrs={"reason": f"only the first {cap} schemas were checked"}))
        return out, f"{sum(1 for r in out if r['object_id'])} skill(s) in {min(len(schemas), cap)} schema(s)"

    def _privileges(self, where: str, cap: int) -> tuple:
        """Privilege rows from the information_schema views (metastore, catalog, schema), with inherited_from where
        the view has it."""
        out = []
        for level, view, obj in (("metastore", "metastore_privileges", "''"),
                                 ("catalog", "catalog_privileges", "catalog_name"),
                                 ("schema", "schema_privileges", "concat(catalog_name, '.', schema_name)")):
            sql = (f"SELECT '{level}' AS level, {obj} AS object, grantee, privilege_type, {{inh}} AS inherited_from "
                   f"FROM system.information_schema.{view} WHERE {where} LIMIT {cap + 1}")
            rows, e = _try(lambda s=sql: self.sql(s.format(inh="inherited_from")))
            known = e is None                     # without the inherited_from column inheritance stays unknown (null)
            if e is not None:
                rows, e = _try(lambda s=sql: self.sql(s.format(inh="CAST(NULL AS STRING)")))
            if e is not None:
                out.append(failed_record(level, "privilege", e, f"information_schema.{view}"))
                continue
            for r in rows:
                inh = r.get("inherited_from") if known else None
                src = inh if inh and str(inh).upper() != "NONE" else None
                out.append(record(level, "privilege", name_ref(r.get("object")), f"information_schema.{view}",
                                  r.get("privilege_type"),
                                  inheritance=("inherited" if src else "set_here") if known else None,
                                  attrs={"grantee": principal_ref(r.get("grantee")), "inherited_from": src}))
            if len(rows) > cap:
                out.append(record(level, "listing", "", f"information_schema.{view}", "rows", state="partial",
                                  attrs={"reason": f"more than {cap} rows: the first {cap + 1} were read"}))
        return out, None

    # B-10 builder routes: owners and CREATE CATALOG / SCHEMA / SERVICE / CONNECTION / FUNCTION / MANAGE grants
    def b10(self, cap: int = DETAIL_CAP):
        privs = ",".join(f"'{p}'" for p in BUILDER_PRIVS)
        out, _ = self._privileges(f"privilege_type IN ({privs})", cap)
        for level, sql in (("catalog", "SELECT catalog_name AS object, catalog_owner AS owner FROM "
                                       f"system.information_schema.catalogs LIMIT {cap + 1}"),):
            rows, e = _try(lambda s=sql: self.sql(s))
            if e is not None:
                out.append(failed_record(level, "owner", e, "information_schema.catalogs"))
                continue
            out += [record(level, "owner", name_ref(r.get("object")), "information_schema.catalogs", "owner",
                           attrs={"owner": principal_ref(r.get("owner"))}) for r in rows]
        ms, e = _try(lambda: self.w.metastores.summary().as_dict())
        if e is None:
            out.append(record("metastore", "owner", ms.get("metastore_id"), "metastore-summary", "owner",
                              attrs={"owner": principal_ref(ms.get("owner"))}))
        n = sum(1 for r in out if r["object_type"] == "privilege" and r["collection_state"] == "observed")
        return out or [record("metastore", "privilege", "", "information_schema", state="empty")], \
            f"{n} builder privilege grant(s) visible to the caller"

    # B-11 effective 'account users' privileges, with where they are inherited from
    def b11(self, cap: int = DETAIL_CAP):
        who = ",".join(f"'{p}'" for p in EVERYONE)
        out, _ = self._privileges(f"lower(grantee) IN ({who})", cap)
        return out or [record("metastore", "privilege", "", "information_schema", state="empty")], \
            f"{sum(1 for r in out if r['collection_state'] == 'observed')} privilege(s) held by everyone"

    # B-12 governed tags, and where system.block_default_access is applied
    def b12(self, cap: int = DETAIL_CAP):
        out = []
        tps, e = _try(lambda: self.r.pages("/api/2.1/tag-policies", "tag_policies"))
        if e is not None:
            out.append(failed_record("account", "tag_policy", e, "tag-policies"))
        else:
            out.append(record("account", "tag_policy", "", "tag-policies", "count", effective=len(tps),
                              state="observed" if tps else "empty"))
        for t in [t for t in tps or [] if str(t.get("tag_key") or "").startswith("system.")]:
            out.append(record("account", "tag_policy", t.get("id"), "tag-policies", t.get("tag_key"),
                              attrs={"values": len(t.get("values") or []),
                                     "assignment_locked": t.get("assignment_locked"),
                                     "propagation": (t.get("propagation_config") or {}).get("enabled")}))
        for level, view, obj in (("catalog", "catalog_tags", "catalog_name"),
                                 ("schema", "schema_tags", "concat(catalog_name, '.', schema_name)"),
                                 ("object", "table_tags", "concat(catalog_name, '.', schema_name, '.', table_name)")):
            rows, e = _try(lambda v=view, o=obj: self.sql(
                f"SELECT {o} AS object, tag_value FROM system.information_schema.{v} "
                f"WHERE tag_name = '{BLOCK_DEFAULT_TAG}' LIMIT {cap + 1}"))
            if e is not None:
                out.append(failed_record(level, "tag_assignment", e, f"information_schema.{view}", BLOCK_DEFAULT_TAG))
            elif not rows:
                out.append(record(level, "tag_assignment", "", f"information_schema.{view}", BLOCK_DEFAULT_TAG,
                                  state="empty"))
            for r in rows or []:
                out.append(record(level, "tag_assignment", name_ref(r.get("object")), f"information_schema.{view}",
                                  BLOCK_DEFAULT_TAG, explicit=r.get("tag_value"), effective=r.get("tag_value"),
                                  inheritance="set_here"))
        placed = sum(1 for r in out if r["object_type"] == "tag_assignment" and r["object_id"])
        return out, f"{len(tps or [])} governed tag(s); {BLOCK_DEFAULT_TAG} applied on {placed} object(s)"

    # S-02 serving endpoints: type and who can query
    def s02(self):
        eps, e = _try(lambda: self.r.get("/api/2.0/serving-endpoints").get("endpoints") or [])
        if e is not None:
            return [failed_record("workspace", "serving_endpoint", e, "serving-endpoints")], "not listable"
        if not eps:
            return [record("workspace", "serving_endpoint", "", "serving-endpoints", state="empty")], "none"

        def one(ep):
            full, e1 = _try(lambda: self.r.get(f"/api/2.0/serving-endpoints/{ep.get('name')}"))
            full = full or ep
            acl, e2 = _try(lambda: self.r.get(f"/api/2.0/permissions/serving-endpoints/{full.get('id')}"))
            gw = full.get("ai_gateway") or {}
            return record("workspace", "serving_endpoint", name_ref(full.get("name")), "serving-endpoints", "configuration",
                          attrs={"type": endpoint_type(full), "task": full.get("task"),
                                 "ready": (full.get("state") or {}).get("ready"),
                                 "usage_tracking": (gw.get("usage_tracking_config") or {}).get("enabled"),
                                 "inference_table": (gw.get("inference_table_config") or {}).get("enabled"),
                                 "rate_limits": len(gw.get("rate_limits") or []) if gw else None,
                                 "guardrails": sorted((gw.get("guardrails") or {})) if gw else None,
                                 "acl": acl_summary(acl) if e2 is None else None,
                                 "acl_state": "observed" if e2 is None else error_state(e2),
                                 "full_config": e1 is None})
        recs = parallel(one, eps)
        kinds = {}
        for r in recs:
            k = json.loads(r["attributes"])["type"]
            kinds[k] = kinds.get(k, 0) + 1
        return recs, f"{len(recs)} serving endpoint(s): " + ", ".join(f"{k} {v}" for k, v in sorted(kinds.items()))

    # S-03 Databricks Apps: user API scopes, resources, permissions
    def s03(self):
        apps, e = _try(lambda: self.r.pages("/api/2.0/apps", "apps"))
        if e is not None:
            return [failed_record("workspace", "app", e, "apps")], "not listable"
        if not apps:
            return [record("workspace", "app", "", "apps", state="empty")], "no apps"

        def one(a):
            acl, e2 = _try(lambda: self.r.get(f"/api/2.0/permissions/apps/{a.get('name')}"))
            return record("workspace", "app", name_ref(a.get("name")), "apps", "configuration", attrs={
                "user_api_scopes": a.get("user_api_scopes") or a.get("effective_user_api_scopes"),
                "resources": sorted({next((k for k in r if k not in ("name", "description")), "?")
                                     for r in a.get("resources") or []}),
                "compute_status": (a.get("compute_status") or {}).get("state"),
                "app_service_principal": principal_ref(a.get("service_principal_client_id"), "service_principal")
                if a.get("service_principal_client_id") else None,
                "acl": acl_summary(acl) if e2 is None else None,
                "acl_state": "observed" if e2 is None else error_state(e2)})
        return parallel(one, apps), f"{len(apps)} app(s)"

    # V-03 AI Search (Vector Search) endpoints and indexes with their ACLs
    def v03(self):
        eps, e = _try(lambda: self.r.pages("/api/2.0/vector-search/endpoints", "endpoints"))
        if e is not None:
            return [failed_record("workspace", "vector_search_endpoint", e, "vector-search/endpoints")], "not listable"
        if not eps:
            return [record("workspace", "vector_search_endpoint", "", "vector-search/endpoints", state="empty")], \
                "no AI Search endpoints"
        out = []
        for ep in eps:
            acl, e2 = _try(lambda: self.r.get(f"/api/2.0/permissions/vector-search-endpoints/{ep.get('id')}"))
            out.append(record("workspace", "vector_search_endpoint", name_ref(ep.get("name")), "vector-search/endpoints",
                              "configuration", attrs={"endpoint_type": ep.get("endpoint_type"),
                                                      "state": (ep.get("endpoint_status") or {}).get("state"),
                                                      "indexes": ep.get("num_indexes"),
                                                      "acl": acl_summary(acl) if e2 is None else None,
                                                      "acl_state": "observed" if e2 is None else error_state(e2)}))
            idx, e3 = _try(lambda: self.r.pages("/api/2.0/vector-search/indexes", "vector_indexes",
                                                {"endpoint_name": ep.get("name")}))
            if e3 is not None:
                out.append(failed_record("object", "vector_search_index", e3, "vector-search/indexes",
                                         object_id=name_ref(ep.get("name"))))
            for ix in idx or []:
                g, e4 = _try(lambda: self.r.get(f"/api/2.1/unity-catalog/permissions/table/{ix.get('name')}"))
                out.append(record("object", "vector_search_index", name_ref(ix.get("name")), "vector-search/indexes",
                                  "configuration", attrs={"endpoint": name_ref(ep.get("name")),
                                                          "index_type": ix.get("index_type"),
                                                          "grants_direct": grants_summary(
                                                              (g or {}).get("privilege_assignments"))
                                                          if e4 is None else None,
                                                          "grants_state": "observed" if e4 is None
                                                          else error_state(e4)}))
        return out, f"{len(eps)} AI Search endpoint(s), {sum(1 for r in out if r['object_type'] == 'vector_search_index')} index(es)"

    # R-02 Knowledge Assistants and supervisor agents
    def r02(self):
        out = []
        for kind, lister, perms in (
                ("knowledge_assistant", lambda: self.w.knowledge_assistants.list_knowledge_assistants(),
                 lambda x: self.w.knowledge_assistants.get_permissions(x)),
                ("supervisor_agent", lambda: self.w.supervisor_agents.list_supervisor_agents(),
                 lambda x: self.w.supervisor_agents.get_permissions(x))):
            items, e = _try(lambda f=lister: [x.as_dict() for x in f()])
            if e is not None:
                out.append(failed_record("workspace", kind, e, kind + "s"))
                continue
            if not items:
                out.append(record("workspace", kind, "", kind + "s", state="empty"))
            for x in items:
                xid = x.get("id") or x.get("name")
                acl, e2 = _try(lambda i=xid, p=perms: p(i).as_dict())
                tools = None
                if kind == "supervisor_agent":
                    tl, e3 = _try(lambda: [t.as_dict() for t in self.w.supervisor_agents.list_tools(x.get("name"))])
                    tools = [{"tool_type": t.get("tool_type"), "name_hash": name_hash(t.get("name"))} for t in tl or []] \
                        if e3 is None else None
                out.append(record("workspace", kind, xid if _UUID_RE.fullmatch(str(xid or "")) else name_ref(xid),
                                  kind + "s", "configuration", attrs={
                    "display_name_hash": name_hash(x.get("display_name")), "state": x.get("state") or x.get("status"),
                    "endpoint": name_ref(x.get("endpoint_name")), "tools": tools,
                    "acl": acl_summary(acl) if e2 is None else None,
                    "acl_state": "observed" if e2 is None else error_state(e2)}))
        return out, f"{sum(1 for r in out if r['object_id'])} Knowledge Assistant / supervisor agent(s)"

    # C-03 SQL warehouse timeouts
    def c03(self):
        out = []
        cfg, e = _try(lambda: self.w.warehouses.get_workspace_warehouse_config().as_dict())
        if e is not None:
            out.append(failed_record("workspace", "warehouse_config", e, "sql/config/warehouses", "STATEMENT_TIMEOUT"))
        else:
            pairs = {p.get("key"): p.get("value") for p in ((cfg.get("sql_configuration_parameters") or {})
                                                             .get("configuration_pairs") or [])}
            v = pairs.get("STATEMENT_TIMEOUT")
            out.append(record("workspace", "warehouse_config", "", "sql/config/warehouses", "STATEMENT_TIMEOUT",
                              v, v, "set_here" if v is not None else "default", "observed" if v is not None
                              else "empty"))
        whs, e = _try(lambda: self.r.get("/api/2.0/sql/warehouses").get("warehouses") or [])
        if e is not None:
            out.append(failed_record("workspace", "warehouse", e, "sql/warehouses"))
        for listed in whs or []:
            got, e2 = _try(lambda i=listed.get("id"): self.r.get(f"/api/2.0/sql/warehouses/{i}"))
            wh = got or listed
            st = wh.get("statement_timeout")
            out.append(record("workspace", "warehouse", wh.get("id"), "sql/warehouses", "statement_timeout",
                              explicit=st, effective=st if st else None,
                              inheritance="set_here" if st else None,
                              state="observed" if "statement_timeout" in wh else "not_exposed",
                              attrs={"name_hash": name_hash(wh.get("name")), "auto_stop_mins": wh.get("auto_stop_mins"),
                                     "serverless": wh.get("enable_serverless_compute"),
                                     "type": wh.get("warehouse_type"), "size": wh.get("cluster_size"),
                                     "max_clusters": wh.get("max_num_clusters"),
                                     "audit_warehouse": wh.get("id") == self.warehouse_id}))
        return out, f"{len(whs or [])} SQL warehouse(s)"

    # O-04 availability of the system tables the evidence relies on
    def o04(self):
        out = []
        for t in SYSTEM_TABLES:
            _, me = _try(lambda t=t: self.w.tables.get(t))
            rows, qe = (None, None)
            if me is None:
                rows, qe = _try(lambda t=t: self.sql(f"SELECT 1 AS x FROM {t} LIMIT 1"))
            st, obs = system_table_state(me, qe, rows)
            out.append(record("metastore", "system_table", t, "tables.get + SELECT 1 LIMIT 1", "availability",
                              effective=obs, state=st,
                              attrs={"error": error_info(me or qe)} if (me or qe) is not None else None))
        return out, ", ".join(f"{r['object_id']} {r['collection_state']}" for r in out)

    def collect(self, only=None) -> dict:
        """{test_id: (records, headline)} for every workspace check (a failing collector becomes one record)."""
        out = {}
        for tid in WORKSPACE_CHECKS:
            if only and tid not in only:
                continue
            out[tid] = run_check(tid, getattr(self, tid.replace("-", "").lower()), self.r, "workspace")
        return out


# --------------------------------------------------------------------------------------------
# Account collectors (shell only; an account admin's own login; GET only)
# --------------------------------------------------------------------------------------------
M2M_AUTH = ("oauth-m2m", "azure-client-secret", "github-oidc", "azure-devops-oidc", "env-oidc", "file-oidc")


def account_profile_problem(cfg) -> str | None:
    """Why an account profile can't be used for the inventory (None if it can): it must be an account login of a
    person, never a service principal (client credentials / workload identity)."""
    host = str(getattr(cfg, "host", "") or "")
    if not getattr(cfg, "account_id", None):
        return "the profile has no account_id (it isn't an account profile)"
    if "accounts." not in host and "accounts-dod." not in host:
        return f"the profile's host {host!r} isn't an account console host"
    auth = str(getattr(cfg, "auth_type", "") or "").lower()
    if getattr(cfg, "client_secret", None) or auth in M2M_AUTH or "m2m" in auth:
        return "the profile authenticates as a service principal; use your own account login (databricks auth login)"
    return None


def workspace_match(ws: dict | None, host: str) -> str | None:
    """None if the account's workspace record is the workspace at `host` (deployment name = the host's first label),
    else why not."""
    if not ws:
        return "the account has no workspace with this workspace's ID"
    label = (urlparse(host).hostname or host).split(".")[0].lower()
    dep = str(ws.get("deployment_name") or "").lower()
    if dep and dep != label:
        return "the account's workspace with this ID has another deployment name"
    return None


def network_modes(policy: dict | None) -> dict:
    """Restriction and enforcement modes of a network policy (ingress, ingress dry run, egress)."""
    p = policy or {}
    eg = (p.get("egress") or {}).get("network_access") or {}

    def ing(x):
        x = x or {}
        return {k: (x.get(k) or {}).get("restriction_mode") for k in ("public_access", "private_access",
                                                                     "cross_workspace_access") if k in x} or None
    return {"egress_restriction": eg.get("restriction_mode"),
            "egress_enforcement": (eg.get("policy_enforcement") or {}).get("enforcement_mode"),
            "egress_internet_destinations": len(eg.get("allowed_internet_destinations") or []) if eg else None,
            "egress_storage_destinations": len(eg.get("allowed_storage_destinations") or []) if eg else None,
            "ingress": ing(p.get("ingress")) if "ingress" in p else None,
            "ingress_dry_run": ing(p.get("ingress_dry_run")) if "ingress_dry_run" in p else None}


def budget_targets(budget: dict, ws_id: str) -> bool:
    """True if a budget's filter names this workspace."""
    f = (budget or {}).get("filter") or {}
    ws = f.get("workspace_id") or {}
    vals = ws.get("values") if isinstance(ws, dict) else ws
    return str(ws_id) in {str(v) for v in (vals or [])}


class AccountInventory:
    """Account-level records for one workspace. `a`: an AccountClient (an account admin's own login)."""

    def __init__(self, a, ws_id: str, host: str, sleep=None):
        self.a, self.ws_id, self.host = a, str(ws_id), host
        self.acc = a.config.account_id
        self.r = ReadOnly(a.api_client)
        self._settings = {}

    def base(self) -> str:
        return f"/api/2.0/accounts/{self.acc}"

    def p10(self):
        meta, e = _try(lambda: [m.as_dict() for m in self.a.settings_v2.list_account_settings_metadata()])
        if e is not None:
            return [failed_record("account", "setting", e, "account-settings-v2")], "account settings not listable"
        recs = _settings_records("account", "account-settings-v2", meta,
                                 lambda n: self.a.settings_v2.get_public_account_setting(n).as_dict())
        self._settings = {r["key"]: r for r in recs}
        return recs, f"{len(recs)} account setting(s) listed in settings metadata"

    def setting(self, key: str):
        if key not in self._settings:
            v, e = _try(lambda: self.a.settings_v2.get_public_account_setting(key).as_dict())
            self._settings[key] = ({"effective_value": jv(setting_values(v)[1])} if e is None else
                                   {"effective_value": None})
        raw = self._settings[key].get("effective_value")
        return json.loads(raw) if raw else None

    def p11(self):
        out = []
        assist = self.setting(AI_ASSISTANT_SETTING)
        device = self.setting("account_device_code_authorization")
        out.append(record("account", "setting", "", "account-settings-v2", AI_ASSISTANT_SETTING, effective=assist,
                          state="observed" if assist is not None else "not_collected"))
        out.append(record("account", "setting", "", "account-settings-v2", "account_device_code_authorization",
                          effective=device, state="observed" if device is not None else "not_collected"))
        pub, e = _try(lambda: self.r.pages(f"{self.base()}/oauth2/published-app-integrations", "apps"))
        if e is not None:
            out.append(failed_record("account", "oauth_integration", e, "published-app-integrations"))
        cus, e2 = _try(lambda: self.r.pages(f"{self.base()}/oauth2/custom-app-integrations", "apps"))
        if e2 is not None:
            out.append(failed_record("account", "oauth_integration", e2, "custom-app-integrations"))
        out += [integration_record(p, True, assist) for p in pub or []]
        out += [integration_record(c, False, assist) for c in cus or []]
        flagged = sum(1 for r in out if r["object_type"] == "oauth_integration" and r["attributes"]
                      and json.loads(r["attributes"]).get("ai_or_mcp_hints"))
        return out, (f"{len(pub or [])} published and {len(cus or [])} custom integration(s); {flagged} with "
                     f"AI-assistant / MCP hints; {AI_ASSISTANT_SETTING}={assist}")

    def p14(self):
        lists, e = _try(lambda: self.r.get(f"{self.base()}/ip-access-lists").get("ip_access_lists") or [])
        if e is not None:
            return [failed_record("account", "ip_access_list", e, "account ip-access-lists")], "not readable"
        counts = {"lists": len(lists), "enabled": sum(1 for x in lists if x.get("enabled")),
                  "allow": sum(1 for x in lists if x.get("list_type") == "ALLOW"),
                  "block": sum(1 for x in lists if x.get("list_type") == "BLOCK"),
                  "addresses": sum(int(x.get("address_count") or 0) for x in lists)}
        return [record("account", "ip_access_list", "", "account ip-access-lists", "counts", effective=counts,
                       state="observed" if lists else "empty")], f"{counts['lists']} account IP access list(s)"

    def p15(self):
        out = []
        ws, e = _try(lambda: self.r.get(f"{self.base()}/workspaces/{self.ws_id}"))
        if e is None:
            out.append(record("account", "workspace", self.ws_id, "accounts/workspaces", "configuration",
                              attrs={k: ws.get(k) for k in ("aws_region", "location", "cloud", "pricing_tier",
                                                            "compute_mode", "workspace_status") if k in ws}))
        att, e = _try(lambda: self.r.get(f"{self.base()}/workspaces/{self.ws_id}/network"))
        pols, e2 = _try(lambda: self.r.pages(f"{self.base()}/network-policies", "items"))
        if e2 is not None:
            out.append(failed_record("account", "network_policy", e2, "network-policies"))
        else:
            out.append(record("account", "network_policy", "", "network-policies", "count", effective=len(pols),
                              state="observed" if pols else "empty"))
            acct = next((p for p in pols if p.get("network_policy_id") == "account-policy"), None)
            if acct:
                out.append(record("account", "network_policy", "account-policy", "network-policies",
                                  "account_resource_policy", attrs={**network_modes(acct),
                                                                    "ingress_enforced": "ingress" in acct,
                                                                    "ingress_dry_run": "ingress_dry_run" in acct}))
        if e is not None:
            out.append(failed_record("workspace", "network_attachment", e, "workspaces/network"))
        else:
            pid = (att or {}).get("network_policy_id")
            out.append(record("workspace", "network_attachment", self.ws_id, "workspaces/network",
                              "network_policy_id", explicit=pid, effective=pid, state="observed" if pid else "empty"))
            if pid:
                pol, e3 = _try(lambda: self.r.get(f"{self.base()}/network-policies/{pid}"))
                out.append(failed_record("account", "network_policy", e3, "network-policies", object_id=pid)
                           if e3 is not None else
                           record("account", "network_policy", pid, "network-policies", "attached_policy",
                                  attrs=network_modes(pol)))
        return out, f"{len(pols or [])} network policies; attached: {(att or {}).get('network_policy_id')}"

    def c04(self, cap: int = DETAIL_CAP):
        out = []
        for key in ("unity_aigw_budget", "unity_aigw_budget_v2"):
            v = self.setting(key)
            out.append(record("account", "setting", "", "account-settings-v2", key, effective=v,
                              state="observed" if v is not None else "not_collected"))
        bs, e = _try(lambda: self.r.pages(f"/api/2.1/accounts/{self.acc}/budgets", "budgets"))
        if e is not None:
            out.append(failed_record("account", "budget", e, "budgets"))
        else:
            mine = [b for b in bs if budget_targets(b, self.ws_id)]
            out.append(record("account", "budget", "", "budgets", "count", effective={"all": len(bs),
                                                                                       "this_workspace": len(mine)},
                              state="observed" if bs else "empty"))
            for b in mine[:cap]:              # no amounts: name, target, whether alerts / blocking actions exist
                alerts = b.get("alert_configurations") or []
                acts = [str(x.get("action_type") or "") for a in alerts for x in a.get("action_configurations") or []]
                out.append(record("account", "budget", b.get("budget_configuration_id"), "budgets",
                                  name_hash(b.get("display_name")), attrs={
                                      "targets_this_workspace": True, "alerts_configured": bool(alerts),
                                      "blocking_actions_configured": any(
                                          k in t for t in acts for k in ("BLOCK", "STOP", "DISABLE", "ENFORCE")),
                                      "threshold_count": sum(1 for a in alerts if a.get("quantity_threshold"))}))
        bp, e = _try(lambda: self.r.pages(f"{self.base()}/budget-policies", "policies"))
        if e is not None:
            out.append(failed_record("account", "budget_policy", e, "budget-policies"))
        else:
            mine = [p for p in bp if str(self.ws_id) in {str(x) for x in p.get("binding_workspace_ids") or []}]
            out.append(record("account", "budget_policy", "", "budget-policies", "count",
                              effective={"all": len(bp), "bound_to_this_workspace": len(mine)},
                              state="observed" if bp else "empty"))
            for p in mine[:cap]:
                out.append(record("account", "budget_policy", p.get("policy_id"), "budget-policies",
                                  name_hash(p.get("policy_name")), attrs={"bound_workspaces": len(p.get("binding_workspace_ids")
                                                                                       or [])}))
        return out, "budgets and budget policies of this workspace"

    def collect(self) -> dict:
        out = {}
        for tid in ACCOUNT_CHECKS:
            out[tid] = run_check(tid, getattr(self, tid.replace("-", "").lower()), self.r, "account")
        return out
