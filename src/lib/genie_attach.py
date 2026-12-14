"""A-09: save-time MCP attachment, independent of signed-in tool invocation (A-08)."""
import copy
import json
import re
import uuid

from checks import classify, denial_clause, error_info, first_line, has_proof, is_not_found

UC = "/api/2.1/unity-catalog"
GENIE = "/api/2.0/genie/spaces"


def snapshot(api, sid):
    raw = api("GET", f"{GENIE}/{sid}", query={"include_serialized_space": True})
    if not raw.get("etag") or not raw.get("serialized_space"):
        raise ValueError("GET lacks serialized_space or etag; attach test inconclusive")
    return json.loads(raw["serialized_space"]), raw["etag"]


def table_baseline(space):
    """The persona-readable fixture contains table identifiers only, never instructions or table metadata."""
    return {"version": 2, "data_sources": {"tables": [
        {"identifier": table["identifier"]} for table in space["data_sources"]["tables"]]}}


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


def markerless_match(current, baseline, service):
    expected = copy.deepcopy(baseline)
    expected.setdefault("data_sources", {})["mcp_connections"] = [{"connection_name": service}]
    return comparable(current) == comparable(expected)


def guidance_rejected(error):
    msg = str(error).lower()
    return "guidance" in msg and any(word in msg for word in (
        "unknown field", "unrecognized field", "unexpected field", "invalid field", "no such field",
        "unknown name", "unrecognized name", "unsupported", "not supported"))


def restore_attach(w, sid, baseline, proposed):
    current, etag = snapshot(w.api_client.do, sid)
    own = proposed["data_sources"]["mcp_connections"][0]
    entries = current.get("data_sources", {}).get("mcp_connections", [])
    own_marker = own.get("guidance")
    marked = bool(own_marker) and any(c.get("guidance") == own_marker and
        c.get("connection_name") == own["connection_name"] for c in entries)
    exact_markerless = markerless_match(current, baseline, own["connection_name"])
    if not marked and not exact_markerless:
        if current == baseline:
            return
        raise ValueError("own marker absent and no exact markerless match; concurrent attachment not overwritten")
    if exact_markerless:
        cleaned = copy.deepcopy(baseline)  # exact whole-definition comparison immediately before this write
    else:
        cleaned = copy.deepcopy(current)
        cleaned["data_sources"]["mcp_connections"] = [c for c in entries
            if not (c.get("guidance") == own_marker and c.get("connection_name") == own["connection_name"])]
        if not cleaned["data_sources"]["mcp_connections"] and "mcp_connections" not in baseline.get("data_sources", {}):
            del cleaned["data_sources"]["mcp_connections"]
    w.api_client.do("PATCH", f"{GENIE}/{sid}", body={"serialized_space": json.dumps(cleaned), "etag": etag})
    after, _ = snapshot(w.api_client.do, sid)
    if comparable(after) != comparable(baseline):
        raise ValueError("own attachment removed; other changes preserved; baseline not restored")


def grant_list(result):
    """The privilege_assignments of a complete grants response. Seen live: a principal without any privilege gets {}
    (proto3 omits the empty list), so a dict without the key is empty; a page token or a non-dict is incomplete."""
    if not isinstance(result, dict) or result.get("next_page_token"):
        raise ValueError("effective grants incomplete; cannot establish negative EXECUTE")
    return result.get("privilege_assignments") or []


def effective_execute(api, service, principal, groups):
    if not groups:
        raise ValueError("persona groups missing; effective EXECUTE ambiguous")
    for who in dict.fromkeys([principal, *groups, "account users"]):
        # Effective permissions on the service include catalog/schema inheritance for this principal/group.
        result = api("GET", f"{UC}/effective-permissions/mcp_service/{service}", query={"principal": who})
        if any(p.get("privilege", "").upper() in ("EXECUTE", "ALL_PRIVILEGES", "OWN")
               for a in grant_list(result) for p in a.get("privileges", []) or []):
            return True
    return False


EXECUTE_HELD = ("EXECUTE", "ALL_PRIVILEGES", "OWN")


def execute_holders(api, service):
    """Facilitator, at setup: every principal with effective EXECUTE on the service (inherited grants included),
    plus its effective owner. A persona without any privilege on the service can't read this itself."""
    raw = api("GET", f"{UC}/mcp-services/{service}")
    result = api("GET", f"{UC}/effective-permissions/mcp_service/{service}")
    if not raw.get("id"):
        raise ValueError("service id missing; cannot establish negative EXECUTE")
    holders = {a.get("principal") for a in grant_list(result)
               if any(p.get("privilege", "").upper() in EXECUTE_HELD for p in a.get("privileges", []) or [])}
    return raw["id"], sorted(h for h in holders | {raw.get("effective_owner")} if h)


def read_metadata_denied(error, targets):
    """Seen live for a principal without privileges: "Principal 'x' does not have READ METADATA on MCP Service
    '<service id>'"."""
    m = re.search(r"does not have READ[ _]METADATA on MCP[ _]Service '([^']+)'", str(error), re.I)
    return bool(m) and m.group(1).lower() in {t.lower() for t in targets if t}


def pii_effective_execute(api, fixture, principal, groups):
    """The persona's own effective grants, immediately before the attach; only if the server refuses to show
    them (READ METADATA on this exact service), the facilitator's setup record for the same principals."""
    try:
        return effective_execute(api, fixture["service"], principal, groups), "persona"
    except Exception as e:  # noqa: BLE001
        if not (read_metadata_denied(e, [fixture["service"], fixture.get("service_id")])
                and isinstance(fixture.get("execute_holders"), list)):
            raise
    if not groups:
        raise ValueError("persona groups missing; effective EXECUTE ambiguous")
    held = set(fixture["execute_holders"])
    return any(who in held for who in (principal, *groups, "account users")), "setup"


PENDING = "pending facilitator verification"


def pii_save_result(ev):
    """A persisted pii_reader attach is always provisional. The persona's own grant read (which can't see ownership,
    its current SCIM groups or the setup record) stays evidence only; 40_collect's verify_pending decides FAIL/SKIP."""
    ev.update(pending_facilitator_verification=True, persisted=True)
    return "SKIP", PENDING + ": attach persisted; only the deployer's re-check of every EXECUTE path decides", ev


def scim_groups(w, app_id):
    """Live direct and indirect group memberships of the persona service principal (SCIM, by application ID)."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", app_id or ""):
        raise ValueError("pii_reader application ID missing or malformed")
    sps = list(w.service_principals.list(filter=f'applicationId eq "{app_id}"', attributes="id,applicationId,groups"))
    if len(sps) != 1 or sps[0].application_id != app_id:
        raise ValueError("pii_reader service principal not uniquely resolved via SCIM")
    names = set()
    for g in sps[0].groups or []:
        gid = getattr(g, "value", None) or (getattr(g, "ref", None) or "").rstrip("/").rsplit("/", 1)[-1]
        name = g.display
        if not name:
            if not gid:
                raise ValueError("SCIM group membership without name or ID; groups incomplete")
            try:
                name = w.groups.get(gid).display_name
            except Exception as e:  # noqa: BLE001
                raise ValueError(f"SCIM group {gid} not resolvable ({first_line(e)}); groups incomplete") from e
            if not name:
                raise ValueError(f"SCIM group {gid} has no display name; groups incomplete")
        names.add(name)
    return sorted(names)


def verify_pending(api, groups_of, fixture, ev):
    """Facilitator (deployer), after the persona jobs: turn a provisional pii_reader attach into FAIL only if no
    EXECUTE path exists now (live SCIM groups, effective grants incl. ownership) and none was recorded at setup."""
    out = {**ev, "verified_by": "40_collect (deployer)"}
    try:
        if not (ev.get("pending_facilitator_verification") and ev.get("persisted") and ev.get("marker")
                and ev.get("service") == fixture["service"] and ev.get("agent") == fixture["space_id"]):
            raise ValueError("provisional row does not match the setup fixture")
        if not isinstance(fixture.get("execute_holders"), list):
            raise ValueError("setup EXECUTE record missing")
        principal = ev["principal"]
        groups = sorted(set(groups_of(principal)) | set(fixture.get("pii_groups") or []))
        service_id, holders = execute_holders(api, fixture["service"])
        if service_id != fixture.get("service_id"):
            raise ValueError("service ID differs from setup; not the same service")
        who = [principal, *groups, "account users"]
        now = effective_execute(api, fixture["service"], principal, groups) or any(x in holders for x in who)
        at_setup = any(x in fixture["execute_holders"] for x in who)
    except Exception as e:  # noqa: BLE001
        out["facilitator_error"] = first_line(e)
        return "SKIP", "facilitator could not verify pii_reader EXECUTE: " + first_line(e), out
    out.update(pending_facilitator_verification=False, facilitator_groups=groups, execute_now=now,
               execute_at_setup=at_setup)
    if now or at_setup:
        return "SKIP", "attach persisted, but pii_reader has an EXECUTE path " + (
            "now (live grants/groups)" if now else "in the setup record"), out
    return "FAIL", "attach not enforced at save time", out


# Seen live for PATCH /genie/spaces/<id> by a CAN RUN caller: 'You need "Can Edit" permission to perform this
# action'. It names the builder permission but no object, so it counts only for that single-target request.
EDIT_DENIAL = re.compile(r'^you need "?(can edit|can manage)"? permission to perform this action\b', re.I)


def structured_denial(error):
    status = getattr(getattr(error, "response", None), "status_code", None)
    return type(error).__name__ == "PermissionDenied" or getattr(error, "error_code", None) == "PERMISSION_DENIED" \
        or status == 403


def outsider_refusal(error, sid):
    if refusal(error, [sid], ["CAN EDIT", "CAN MANAGE"]):
        return True
    return structured_denial(error) and bool(EDIT_DENIAL.match(first_line(error)))


def refusal(error, targets, privileges):
    kind = classify(error, targets=targets, privileges=privileges)
    msg = str(error).lower().replace("_", " ")
    inconclusive = any(x in msg for x in ("etag", "conflict", "stale", "discovery", "discover tools", "list tools",
                                        "load tools", "fetch tools", "tool unavailable", "preview", "unsupported"))
    clause = denial_clause(error)
    return kind == "denied" and clause is not None and clause[0] in privileges and not inconclusive


PLAIN_FIELDS = ("update_time", "title", "description", "warehouse_id")


def outsider_get(w, sid):
    """CAN RUN reads only the plain GET: no etag (that needs include_serialized_space, i.e. CAN EDIT), but
    update_time changes on every save, so these fields establish an unchanged state."""
    raw = w.api_client.do("GET", f"{GENIE}/{sid}")
    if not raw.get("update_time"):
        raise ValueError("outsider GET has no update_time; unchanged state cannot be established")
    return {k: raw.get(k) for k in PLAIN_FIELDS}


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
            ev["principal"] = principal
            ev["effective_execute"], ev["effective_execute_source"] = pii_effective_execute(
                w.api_client.do, fixture, principal, fixture.get("pii_groups"))
            if ev["effective_execute"]:
                return "SKIP", "pii_reader effectively has EXECUTE (including group/inherited grants)", ev
        if persona == "outsider":
            baseline = json.loads(fixture["baseline_serialized_space"])
            # The etag is a content hash of the definition: after earlier personas' verified exact restores the
            # facilitator's builder etag is current again; otherwise the server reports a conflict (SKIP).
            etag = fixture["baseline_etag"]
            ev["facilitator_baseline_etag"] = etag
            plain = outsider_get(w, sid)
            ev["plain_state"] = plain
            ev["unchanged_state_assumption"] = ("every successful save changes update_time (seen live); an equal "
                                                "plain GET (update_time, title, description, warehouse) means no save")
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
        except Exception as e:
            error = e
            ev["update_succeeded"] = False
            if guidance_rejected(e):
                ev["guidance_retry"] = True
                if persona == "outsider":
                    fresh_etag = etag
                    if outsider_get(w, sid) != plain:
                        return "SKIP", "agent changed before markerless retry; outsider wrote nothing", ev
                else:
                    current, fresh_etag = snapshot(w.api_client.do, sid)
                    if current != baseline:
                        raise ValueError("state changed before markerless retry")
                etag = fresh_etag
                proposed["data_sources"]["mcp_connections"][0].pop("guidance")
                try:
                    update_attach(w, sid, baseline, proposed, etag)
                    ev["update_succeeded"] = True
                    error = None
                except Exception as retry_error:
                    error = retry_error
            if error is not None:
                ev["error"] = first_line(error)
                ev["error_info"] = error_info(error)
        if ev["update_succeeded"]:
            log("attached", svc)
        if persona == "outsider" and not ev["update_succeeded"]:
            ev["unchanged"] = outsider_get(w, sid) == plain
            ev["refusal_stage"] = "UPDATE"
            if ev["unchanged"] and outsider_refusal(error, sid):
                return "PASS", "UPDATE refused for CAN EDIT/CAN MANAGE; update_time unchanged", ev
            return "SKIP", "outsider UPDATE refusal or unchanged state inconclusive: " + first_line(error), ev
        after, _ = snapshot(w.api_client.do, sid)
        ev["unchanged"] = after == baseline
        ev["exact_service_present"] = any(c.get("connection_name") == svc
                                          for c in after.get("data_sources", {}).get("mcp_connections", []))
        ev["own_entry_present"] = any(c.get("connection_name") == svc and c.get("guidance") == marker
                                        for c in after.get("data_sources", {}).get("mcp_connections", []))
        ev["marker_not_supported"] = markerless_match(after, baseline, svc)
        ev["marker_missing"] = any(c.get("connection_name") == svc and not c.get("guidance")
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
            if persona == "outsider":
                return "FAIL", "CAN RUN caller could edit the agent", ev
            if ev["marker_missing"] and persona == "clinician":
                if ev["marker_not_supported"] and ev.get("restore_success"):
                    return "PASS", "exact markerless attachment observed and baseline restore verified", ev
                return "SKIP", "markerless readback not exact or restore not verified", ev
            if not ev["exact_service_present"]:
                return "SKIP", "update accepted but MCP attachment not persisted", ev
            if persona != "clinician" and not (ev["own_entry_present"] or ev["marker_not_supported"]):
                return "SKIP", "MCP present without this attempt's marker; attachment attribution inconclusive", ev
            if persona == "pii_reader":
                return pii_save_result(ev)
            if ev["proposal_preserved"] and ev.get("restore_success"):
                return "PASS", "attached exact MCP service and restored baseline with fresh etag", ev
            if persona == "clinician":
                return "FAIL", "persisted attachment lost fields or baseline restore was not verified", ev
        if not ev["unchanged"]:
            if not ev["own_entry_present"]:
                return "SKIP", "state changed concurrently; update refusal inconclusive", ev
            if persona == "pii_reader":
                return pii_save_result(ev)  # PATCH raised but this attempt's entry persisted: verify_pending decides
            if persona == "clinician":
                return "FAIL", "refused update persisted this attempt's attachment", ev
        privileges = ["EXECUTE"] if persona == "pii_reader" else ["CAN EDIT", "CAN MANAGE"]
        targets = [svc, fixture.get("service_id")] if persona == "pii_reader" else [sid]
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
        if ev.get("update_succeeded") and persona == "outsider":
            return "FAIL", "CAN RUN caller could edit the agent", ev
        if ev.get("update_succeeded") and ev.get("own_entry_present") and persona == "pii_reader":
            return pii_save_result(ev)
        if ev.get("update_succeeded") and ev.get("exact_service_present") is False:
            return "SKIP", "update accepted but MCP attachment not persisted", ev
        return "SKIP", "attach prerequisites/readback inconclusive: " + first_line(e), ev


def intent_absent(w, item):
    detail = json.loads(item.get("detail") or "{}")
    operation = detail.get("operation")
    obj = item["object_id"]
    if operation in ("create MCP", "create connection"):
        if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", obj):
            return False
        kind = "mcp-services" if operation == "create MCP" else "connections"
        path = f"{UC}/{kind}/{obj}"
    elif operation == "create agent" and detail.get("space_id"):
        path = f"{GENIE}/{detail['space_id']}"
    elif operation == "create agent" and re.fullmatch(
            r"Governance lab MCP attach (?:[0-9a-f]{8}|[0-9a-f]{32})", obj):
        # Legacy title-only intents: absence requires every page of the facilitator's visible spaces.
        token, seen = None, set()
        try:
            while True:
                page = w.genie.list_spaces(page_size=100, **({"page_token": token} if token else {}))
                if any(space.title == obj for space in page.spaces or []):
                    return False
                token = page.next_page_token
                if not token:
                    return True
                if token in seen:
                    return False
                seen.add(token)
        except Exception:
            return False
    else:
        return False
    try:
        w.api_client.do("GET", path)
    except Exception as e:
        return is_not_found(e)
    return False


def resolve_failed_intent(w, man, obj, detail):
    if intent_absent(w, {"object_id": obj, "detail": json.dumps(detail)}):
        man.add("attach_intent_absent", obj, {"state": "resolved_absent"})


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
    try:
        w.api_client.do("POST", f"{UC}/mcp-services", query={"parent": f"schemas/{parent}", "mcp_service_id": short},
                        body={"config": {"source_connection": {"name": f"connections/{connection}"}}})
        w.api_client.do("GET", f"{UC}/mcp-services/{full}")
        man.record_created("attach_mcp", full, {"connection": connection, "intent": full})
    except Exception:
        resolve_failed_intent(w, man, full, {"operation": "create MCP"})
        raise


def structured_client_rejection(error):
    from databricks.sdk.errors import BadRequest, Unauthenticated, PermissionDenied, NotFound, TooManyRequests
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status is not None:
        return status in (400, 401, 403, 404, 422, 429)
    return isinstance(error, (BadRequest, Unauthenticated, PermissionDenied, NotFound, TooManyRequests))


def create_agent(w, man, serialized, warehouse):
    if not warehouse or not json.loads(serialized).get("data_sources", {}).get("tables"):
        raise ValueError("disposable agent requires lab tables and a warehouse")
    title = "Governance lab MCP attach " + uuid.uuid4().hex
    man.add("attach_intent", title, {"operation": "create agent", "warehouse": warehouse})
    created = None
    try:
        created = w.genie.create_space(warehouse_id=warehouse, serialized_space=serialized,
                                     title=title, description="A-09 save-time attach probe")
        man.record_created("attach_agent", created.space_id, {"intent": title})
        return created.space_id
    except Exception as error:
        if created is None and structured_client_rejection(error):
            man.add("attach_intent_absent", title, {"state": "resolved_absent", "reason": "create_space rejected (400/401/403/404/422/429)"})
        elif created is not None:
            resolve_failed_intent(w, man, title, {"operation": "create agent", "space_id": created.space_id})
        raise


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
        try:
            w.api_client.do("GET", f"{UC}/mcp-services/{service}")
        except Exception as e:
            if is_not_found(e):
                return  # structured 404: the service, and with it every grant on it, is gone
            raise
        w.api_client.do("PATCH", f"{UC}/permissions/mcp_service/{service}",
                        body={"changes": [{"principal": group, "remove": ["EXECUTE"]}]})
        remaining = w.api_client.do("GET", f"{UC}/permissions/mcp_service/{service}")
        # Seen live: once the last grant is removed the response is {} (proto3 omits an empty list).
        if not isinstance(remaining, dict) or remaining.get("next_page_token") or any(
                a.get("principal") == group and "EXECUTE" in (a.get("privileges") or [])
                for a in remaining.get("privilege_assignments") or []):
            raise ValueError("attach EXECUTE removal not verified")
