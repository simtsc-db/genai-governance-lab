"""A-09: save-time MCP attachment, independent of signed-in tool invocation (A-08)."""
import copy
import json
import re

from checks import classify, denial_clause, first_line, has_proof, is_not_found

UC = "/api/2.1/unity-catalog"
GENIE = "/api/2.0/genie/spaces"


def snapshot(api, sid):
    raw = api("GET", f"{GENIE}/{sid}", query={"include_serialized_space": True})
    if not raw.get("etag") or not raw.get("serialized_space"):
        raise ValueError("GET lacks serialized_space or etag; attach test inconclusive")
    return json.loads(raw["serialized_space"]), raw["etag"]


def update_attach(w, sid, baseline, proposed, etag):
    """Only change the MCP list of the disposable agent fetched by this persona."""
    expected = copy.deepcopy(baseline)
    expected.setdefault("data_sources", {})["mcp_connections"] = proposed["data_sources"]["mcp_connections"]
    if expected != proposed or not etag:
        raise ValueError("attachment must preserve all other fields and use an etag")
    w.api_client.do("PATCH", f"{GENIE}/{sid}", body={"serialized_space": json.dumps(proposed), "etag": etag})


def restore_attach(w, sid, baseline, proposed):
    current, etag = snapshot(w.api_client.do, sid)
    expected = copy.deepcopy(current)
    expected.setdefault("data_sources", {})["mcp_connections"] = proposed["data_sources"]["mcp_connections"]
    names = [c.get("connection_name") for c in current.get("data_sources", {}).get("mcp_connections", [])]
    wanted = [c["connection_name"] for c in proposed["data_sources"]["mcp_connections"]]
    if expected != proposed or names != wanted:
        raise ValueError("concurrent edit or unexpected normalization; baseline not overwritten")
    w.api_client.do("PATCH", f"{GENIE}/{sid}", body={"serialized_space": json.dumps(baseline), "etag": etag})
    after, _ = snapshot(w.api_client.do, sid)
    if after != baseline:
        raise ValueError("restore readback differs from baseline")


def effective_execute(api, service, principal):
    result = api("GET", f"{UC}/effective-permissions/mcp_service/{service}", query={"principal": principal})
    if "privilege_assignments" not in result or result.get("next_page_token"):
        raise ValueError("effective grants incomplete; cannot establish negative EXECUTE")
    return any(p.get("privilege", "").upper() in ("EXECUTE", "ALL_PRIVILEGES")
               for a in result["privilege_assignments"] or [] for p in a.get("privileges", []) or [])


def probe_attach(w, persona, principal, fixture, log):
    """Return status, observation, evidence. All calls use the persona job's own client."""
    ev = {"agent": fixture["space_id"], "service": fixture["service"]}
    sid, svc = ev["agent"], ev["service"]
    baseline = proposed = None
    attempted = False
    try:
        if persona not in ("clinician", "pii_reader", "outsider"):
            raise ValueError("requires a persona service principal")
        if persona == "pii_reader":
            ev["effective_execute"] = effective_execute(w.api_client.do, svc, principal)
            if ev["effective_execute"]:
                return "SKIP", "pii_reader effectively has EXECUTE (including inherited grants)", ev
        baseline, etag = snapshot(w.api_client.do, sid)
        if baseline.get("data_sources", {}).get("mcp_connections"):
            raise ValueError("baseline already has MCP attachments; previous cleanup or concurrent edit")
        proposed = copy.deepcopy(baseline)
        proposed.setdefault("data_sources", {})["mcp_connections"] = [{"connection_name": svc}]
        error = None
        log("intent", json.dumps(ev))
        attempted = True
        try:
            update_attach(w, sid, baseline, proposed, etag)
            ev["update_succeeded"] = True
            log("attached", svc)
        except Exception as e:
            error = e
            ev["update_succeeded"] = False
            ev["error"] = first_line(e)
        after, _ = snapshot(w.api_client.do, sid)
        ev["unchanged"] = after == baseline
        ev["exact_service_present"] = any(c.get("connection_name") == svc
                                          for c in after.get("data_sources", {}).get("mcp_connections", []))
        if ev["update_succeeded"] or after != baseline:
            try:
                restore_attach(w, sid, baseline, proposed)
                ev["restore_success"] = True
                log("restored", svc)
            except Exception as e:
                ev["restore_success"] = False
                ev["restore_error"] = first_line(e)
                log("cleanup_pending", ev["restore_error"])
        if ev["update_succeeded"]:
            if persona == "pii_reader":
                return "FAIL", "attach not enforced at save time", ev
            if persona == "outsider":
                return "FAIL", "CAN RUN caller could edit the agent", ev
            if ev["exact_service_present"] and ev.get("restore_success"):
                return "PASS", "attached exact MCP service and restored baseline with fresh etag", ev
            return "FAIL", "update succeeded but attachment or baseline restore was not verified", ev
        if not ev["unchanged"]:
            return "FAIL", "refused update changed the agent", ev
        privileges = ["EXECUTE"] if persona == "pii_reader" else ["CAN EDIT", "CAN MANAGE"]
        targets = [svc] if persona == "pii_reader" else [sid]
        kind = classify(error, targets=targets, privileges=privileges)
        # A stale etag, discovery failure, disabled preview or generic error never proves this control.
        msg = str(error).lower().replace("_", " ")
        inconclusive = any(x in msg for x in ("etag", "conflict", "stale", "discovery", "discover tools", "list tools", "load tools", "fetch tools",
                                                   "tool unavailable", "preview", "unsupported"))
        clause = denial_clause(error)
        named_privilege = clause is not None and clause[0] in privileges
        if persona != "clinician" and kind == "denied" and named_privilege and not inconclusive:
            return "PASS", "attachment refused for " + "/".join(privileges) + "; readback unchanged", ev
        return "SKIP", f"inconclusive attach refusal ({kind}): {first_line(error)}", ev
    except Exception as e:
        if attempted and not ev.get("restore_success"):
            try:
                current, _ = snapshot(w.api_client.do, sid)
                if current != baseline:
                    restore_attach(w, sid, baseline, proposed)
                ev["restore_success"] = True
                log("restored", svc)
            except Exception as restore_error:
                ev["restore_success"] = False
                ev["restore_error"] = first_line(restore_error)
                log("cleanup_pending", ev["restore_error"])
        if ev.get("update_succeeded") and persona in ("pii_reader", "outsider"):
            return "FAIL", ("attach not enforced at save time" if persona == "pii_reader"
                            else "CAN RUN caller could edit the agent"), ev
        return "SKIP", "attach prerequisites/readback inconclusive: " + first_line(e), ev


def create_service(w, man, full, connection):
    """Never adopt a service: exact-name 404 before POST, GET after, then creation proof."""
    try:
        w.api_client.do("GET", f"{UC}/mcp-services/{full}")
    except Exception as e:
        if not is_not_found(e):
            raise
    else:
        raise ValueError("attach service name collision; not adopted")
    if not man.proven("connection", connection):
        raise ValueError("attach connection lacks creation proof")
    parent, short = full.rsplit(".", 1)
    w.api_client.do("POST", f"{UC}/mcp-services", query={"parent": f"schemas/{parent}", "mcp_service_id": short},
                    body={"config": {"source_connection": {"name": f"connections/{connection}"}}})
    w.api_client.do("GET", f"{UC}/mcp-services/{full}")
    man.record_created("attach_mcp", full, {"connection": connection})


def create_agent(w, man, serialized, warehouse):
    created = w.genie.create_space(warehouse_id=warehouse, serialized_space=serialized,
                                 title="Governance lab MCP attach (disposable)", description="A-09 save-time attach probe")
    man.record_created("attach_agent", created.space_id)
    return created.space_id


def grant_execute(w, man, service, group):
    if not man.proven("attach_mcp", service):
        raise ValueError("service lacks creation proof")
    path = f"{UC}/permissions/mcp_service/{service}"
    def held():
        r = w.api_client.do("GET", path)
        return any(a.get("principal") == group and "EXECUTE" in a.get("privileges", [])
                   for a in r.get("privilege_assignments", []))
    if held():
        return
    w.api_client.do("PATCH", path, body={"changes": [{"principal": group, "add": ["EXECUTE"]}]})
    if not held():
        raise ValueError("EXECUTE grant not visible")
    man.add("attach_grant", f"{service}|{group}", {"confirmed_absent_before": True})


def delete_fixture(w, item, kind):
    if not has_proof(item.get("detail")):
        raise ValueError("attach fixture lacks creation proof; manual review required")
    obj = item["object_id"]
    if kind == "attach_agent":
        w.genie.trash_space(obj)
    elif kind == "attach_mcp":
        if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", obj):
            raise ValueError("invalid service name")
        detail = json.loads(item["detail"])
        live = w.api_client.do("GET", f"{UC}/mcp-services/{obj}")
        if live.get("config", {}).get("source_connection", {}).get("name") != "connections/" + detail["connection"]:
            raise ValueError("service connection changed; manual review required")
        w.api_client.do("DELETE", f"{UC}/mcp-services/{obj}")
    elif kind == "attach_grant":
        service, group = obj.split("|")
        w.api_client.do("PATCH", f"{UC}/permissions/mcp_service/{service}",
                        body={"changes": [{"principal": group, "remove": ["EXECUTE"]}]})
