"""A-09: save-time MCP attachment, independent of signed-in tool invocation (A-08)."""
import copy
import json
import re
import uuid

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


def comparable(space):
    result = copy.deepcopy(space)
    for entry in result.get("data_sources", {}).get("mcp_connections", []):
        entry.pop("display_name", None)  # server-owned display metadata, never source/configuration fields
    return result


def restore_attach(w, sid, baseline, proposed):
    current, etag = snapshot(w.api_client.do, sid)
    own = proposed["data_sources"]["mcp_connections"][0]
    entries = current.get("data_sources", {}).get("mcp_connections", [])
    if not any(c.get("guidance") == own["guidance"] and c.get("connection_name") == own["connection_name"]
               for c in entries):
        if current == baseline:
            return
        raise ValueError("own marker absent; concurrent attachment not overwritten")
    cleaned = copy.deepcopy(current)
    cleaned["data_sources"]["mcp_connections"] = [c for c in entries
        if not (c.get("guidance") == own["guidance"] and c.get("connection_name") == own["connection_name"])]
    if not cleaned["data_sources"]["mcp_connections"] and "mcp_connections" not in baseline.get("data_sources", {}):
        del cleaned["data_sources"]["mcp_connections"]
    # Remove only this attempt's entry, even if another writer changed other fields.
    w.api_client.do("PATCH", f"{GENIE}/{sid}", body={"serialized_space": json.dumps(cleaned), "etag": etag})
    after, _ = snapshot(w.api_client.do, sid)
    if comparable(after) != comparable(baseline):
        raise ValueError("own attachment removed; other changes preserved; baseline not restored")


def effective_execute(api, service, principal, groups):
    if not groups:
        raise ValueError("persona groups missing; effective EXECUTE ambiguous")
    for who in dict.fromkeys([principal, *groups, "account users"]):
        # Effective permissions on the service include catalog/schema inheritance for this principal/group.
        result = api("GET", f"{UC}/effective-permissions/mcp_service/{service}", query={"principal": who})
        if "privilege_assignments" not in result or result.get("next_page_token"):
            raise ValueError("effective grants incomplete; cannot establish negative EXECUTE")
        if any(p.get("privilege", "").upper() in ("EXECUTE", "ALL_PRIVILEGES", "OWN")
               for a in result["privilege_assignments"] or [] for p in a.get("privileges", []) or []):
            return True
    return False


def refusal(error, targets, privileges):
    kind = classify(error, targets=targets, privileges=privileges)
    msg = str(error).lower().replace("_", " ")
    inconclusive = any(x in msg for x in ("etag", "conflict", "stale", "discovery", "discover tools", "list tools",
                                        "load tools", "fetch tools", "tool unavailable", "preview", "unsupported"))
    clause = denial_clause(error)
    return kind == "denied" and clause is not None and clause[0] in privileges and not inconclusive


def outsider_get(w, sid):
    """CAN RUN can inspect the etag without requesting the builder-only serialized definition."""
    raw = w.api_client.do("GET", f"{GENIE}/{sid}")
    if not raw.get("etag"):
        raise ValueError("outsider GET has no etag; unchanged state cannot be established")
    return raw["etag"]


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
            ev["effective_execute"] = effective_execute(w.api_client.do, svc, principal, fixture.get("pii_groups"))
            if ev["effective_execute"]:
                return "SKIP", "pii_reader effectively has EXECUTE (including group/inherited grants)", ev
        if persona == "outsider":
            before_etag = outsider_get(w, sid)
            try:
                baseline, etag = snapshot(w.api_client.do, sid)
            except Exception as error:
                ev.update(error=first_line(error), unchanged=outsider_get(w, sid) == before_etag,
                          refusal_stage="GET serialized_space")
                if ev["unchanged"] and refusal(error, [sid], ["CAN EDIT", "CAN MANAGE"]):
                    return "PASS", "builder-only GET refused for CAN EDIT/CAN MANAGE; etag unchanged", ev
                return "SKIP", "outsider GET inconclusive; no edit refusal with unchanged state", ev
        else:
            baseline, etag = snapshot(w.api_client.do, sid)
        if baseline.get("data_sources", {}).get("mcp_connections"):
            raise ValueError("baseline already has MCP attachments; previous cleanup or concurrent edit")
        proposed = copy.deepcopy(baseline)
        marker = "A-09 " + persona + " " + uuid.uuid4().hex
        ev["marker"] = marker
        proposed.setdefault("data_sources", {})["mcp_connections"] = [{"connection_name": svc, "guidance": marker}]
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
        ev["own_entry_present"] = any(c.get("connection_name") == svc and c.get("guidance") == marker
                                        for c in after.get("data_sources", {}).get("mcp_connections", []))
        ev["proposal_preserved"] = comparable(after) == comparable(proposed)
        if after != baseline:
            try:
                restore_attach(w, sid, baseline, proposed)
                ev["restore_success"] = True
                log("restored", svc)
            except Exception as e:
                ev["restore_success"] = False
                ev["restore_error"] = first_line(e)
                log("cleanup_pending", ev["restore_error"])
        if ev["update_succeeded"]:
            if not ev["exact_service_present"]:
                return "SKIP", "update accepted but MCP attachment not persisted", ev
            if persona != "clinician" and not ev["own_entry_present"]:
                return "SKIP", "MCP present without this attempt's marker; attachment attribution inconclusive", ev
            if persona == "pii_reader":
                return "FAIL", "attach not enforced at save time", ev
            if persona == "outsider":
                return "FAIL", "CAN RUN caller could edit the agent", ev
            if ev["proposal_preserved"] and ev.get("restore_success"):
                return "PASS", "attached exact MCP service and restored baseline with fresh etag", ev
            return "FAIL", "persisted attachment lost fields or baseline restore was not verified", ev
        if not ev["unchanged"]:
            if not ev["own_entry_present"]:
                return "SKIP", "state changed concurrently; update refusal inconclusive", ev
            return "FAIL", "refused update persisted this attempt's attachment", ev
        privileges = ["EXECUTE"] if persona == "pii_reader" else ["CAN EDIT", "CAN MANAGE"]
        targets = [svc] if persona == "pii_reader" else [sid]
        if persona != "clinician" and refusal(error, targets, privileges):
            return "PASS", "attachment refused for " + "/".join(privileges) + "; readback unchanged", ev
        return "SKIP", f"inconclusive attach refusal: {first_line(error)}", ev
    except Exception as e:
        if attempted and not ev.get("restore_success"):
            try:
                current, _ = snapshot(w.api_client.do, sid)
                ev["exact_service_present"] = any(c.get("connection_name") == svc
                    for c in current.get("data_sources", {}).get("mcp_connections", []))
                ev["own_entry_present"] = any(c.get("connection_name") == svc and c.get("guidance") == marker
                    for c in current.get("data_sources", {}).get("mcp_connections", []))
                if current != baseline:
                    restore_attach(w, sid, baseline, proposed)
                ev["restore_success"] = True
                log("restored", svc)
            except Exception as restore_error:
                ev["restore_success"] = False
                ev["restore_error"] = first_line(restore_error)
                log("cleanup_pending", ev["restore_error"])
        if ev.get("update_succeeded") and ev.get("own_entry_present") and persona in ("pii_reader", "outsider"):
            return "FAIL", ("attach not enforced at save time" if persona == "pii_reader"
                            else "CAN RUN caller could edit the agent"), ev
        if ev.get("update_succeeded") and ev.get("exact_service_present") is False:
            return "SKIP", "update accepted but MCP attachment not persisted", ev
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
    man.add("attach_intent", full, {"connection": connection, "operation": "create MCP", "absent_before": True})
    w.api_client.do("POST", f"{UC}/mcp-services", query={"parent": f"schemas/{parent}", "mcp_service_id": short},
                    body={"config": {"source_connection": {"name": f"connections/{connection}"}}})
    w.api_client.do("GET", f"{UC}/mcp-services/{full}")
    man.record_created("attach_mcp", full, {"connection": connection, "intent": full})


def create_agent(w, man, serialized, warehouse):
    if not warehouse or not json.loads(serialized).get("data_sources", {}).get("tables"):
        raise ValueError("disposable agent requires lab tables and a warehouse")
    title = "Governance lab MCP attach " + uuid.uuid4().hex[:8]
    man.add("attach_intent", title, {"operation": "create agent", "warehouse": warehouse})
    created = w.genie.create_space(warehouse_id=warehouse, serialized_space=serialized,
                                 title=title, description="A-09 save-time attach probe")
    man.record_created("attach_agent", created.space_id, {"intent": title})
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
        try:
            live = w.api_client.do("GET", f"{UC}/mcp-services/{obj}")
        except Exception as e:
            if is_not_found(e):
                return  # structured GET 404 already proves the connection is no longer referenced here
            raise
        if live.get("config", {}).get("source_connection", {}).get("name") != "connections/" + detail["connection"]:
            raise ValueError("service connection changed; manual review required")
        w.api_client.do("DELETE", f"{UC}/mcp-services/{obj}")
        try:
            w.api_client.do("GET", f"{UC}/mcp-services/{obj}")
        except Exception as e:
            if not is_not_found(e):
                raise
        else:
            raise ValueError("MCP deletion not verified: GET did not return 404; keep connection")
    elif kind == "attach_grant":
        service, group = obj.split("|")
        w.api_client.do("PATCH", f"{UC}/permissions/mcp_service/{service}",
                        body={"changes": [{"principal": group, "remove": ["EXECUTE"]}]})
        remaining = w.api_client.do("GET", f"{UC}/permissions/mcp_service/{service}")
        if "privilege_assignments" not in remaining or remaining.get("next_page_token") or any(
                a.get("principal") == group and "EXECUTE" in a.get("privileges", [])
                for a in remaining["privilege_assignments"]):
            raise ValueError("attach EXECUTE removal not verified")
