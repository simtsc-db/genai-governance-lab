"""Save-time attach evidence and cleanup tests; no live API calls."""
import copy
import json
from types import SimpleNamespace as NS

from genie_attach import (probe_attach, update_attach, delete_fixture, create_service, effective_execute, GENIE)

FIXTURE = {"space_id": "a1b2", "service": "cat.tools.attach_mcp", "pii_groups": ["pii-group", "all-facilities"]}
BASE = {"version": 2, "data_sources": {"tables": [{"identifier": "cat.lab.visits"}]},
        "config": {"instructions": ["preserve me"]}}


def content_etag(state):
    return "h" + json.dumps(state, sort_keys=True)


class Api:
    """Live behaviour: the etag is a content hash of the definition and only the builder GET
    (include_serialized_space, CAN EDIT) returns it; the plain GET returns update_time, which every save bumps."""
    def __init__(self, error=None, execute=False):
        self.state = copy.deepcopy(BASE)
        self.error, self.execute = error, execute
        self.saves, self.writes, self.events = 1, [], []
        self.client = NS(api_client=NS(do=self.do))

    @property
    def etag(self):
        return content_etag(self.state)

    def do(self, method, path, **kwargs):
        if "effective-permissions" in path:
            return {"privilege_assignments": [{"privileges": [{"privilege": "EXECUTE"}]}] if self.execute else []}
        if method == "GET":
            plain = {"space_id": "a1b2", "title": "t", "update_time": f"2026-01-01T00:00:{self.saves:02d}Z"}
            if not kwargs.get("query", {}).get("include_serialized_space"):
                return plain
            return {**plain, "serialized_space": json.dumps(self.state), "etag": self.etag}
        body = kwargs["body"]
        assert path == GENIE + "/a1b2" and method == "PATCH"
        assert body["etag"] == self.etag, "must use a current etag, including restore"
        self.writes.append(copy.deepcopy(body))
        if self.error:
            raise ValueError(self.error)
        self.state = json.loads(body["serialized_space"])
        self.saves += 1

    def probe(self, persona):
        fixture = {**FIXTURE, "baseline_serialized_space": json.dumps(BASE), "baseline_etag": content_etag(BASE)}
        return probe_attach(self.client, persona, "persona-app", fixture, lambda *e: self.events.append(e))


def test_attach_clinician_exact_readback_and_fresh_restore():
    api = Api()
    status, _, ev = api.probe("clinician")
    assert status == "PASS" and ev["exact_service_present"] and ev["restore_success"]
    assert api.state == BASE and len(api.writes) == 2
    proposed = json.loads(api.writes[0]["serialized_space"])
    entry = proposed["data_sources"]["mcp_connections"][0]
    assert entry["connection_name"] == FIXTURE["service"] and entry["guidance"].startswith("A-09 clinician ")
    assert proposed["config"] == BASE["config"]


def test_attach_denials_need_the_privilege_and_target():
    cases = [("pii_reader", "User does not have EXECUTE on MCP_SERVICE cat.tools.attach_mcp", "PASS"),
             ("outsider", "User does not have CAN EDIT on space a1b2", "PASS"),
             ("outsider", "User does not have CAN MANAGE on space a1b2", "PASS"),
             ("pii_reader", "User does not have SELECT on Table cat.tools.attach_mcp", "SKIP"),
             ("pii_reader", "User does not have EXECUTE on MCP_SERVICE cat.tools.other", "SKIP"),
             ("pii_reader", "403 permission denied", "SKIP"),
             ("outsider", "User does not have CAN EDIT on space other", "SKIP"),
             ("outsider", "stale etag; User does not have CAN EDIT on space a1b2", "SKIP"),
             ("pii_reader", "preview disabled", "SKIP"),
             ("pii_reader", "tool discovery failed", "SKIP")]
    for persona, error, expected in cases:
        api = Api(error)
        status, _, ev = api.probe(persona)
        assert status == expected, (error, status, ev)
        assert ev["unchanged"] and api.state == BASE


def test_attach_mcp_multiword_securable_denial():
    api = Api("User does not have EXECUTE on MCP service cat.tools.attach_mcp")
    assert api.probe("pii_reader")[0] == "PASS"


def test_attach_negative_success_is_failure_and_restored():
    for persona in ("pii_reader", "outsider"):
        api = Api()
        status, observation, ev = api.probe(persona)
        assert status == ("SKIP" if persona == "pii_reader" else "FAIL") and ev["restore_success"] and api.state == BASE
        if persona == "pii_reader":  # persona never writes the final FAIL; 40_collect's verify_pending decides
            assert observation.startswith("pending facilitator verification") and ev["persisted"]
            assert ev["effective_execute_source"] == "persona" and ev["effective_execute"] is False


def test_attach_effective_execute_skips_before_update():
    api = Api(execute=True)
    assert api.probe("pii_reader")[0] == "SKIP" and not api.writes
    for response in (None, [], {"privilege_assignments": [], "next_page_token": "next"}, {"next_page_token": "n"}):
        try:
            effective_execute(lambda *a, **k: response, FIXTURE["service"], "app", ["pii-group"])
        except ValueError:
            pass
        else:
            raise AssertionError("incomplete grants must not establish absence")


def test_effective_execute_reads_the_live_empty_response_as_no_grants():
    """Live on ai-lab: effective-permissions?principal=<no privileges> returns {} (SP, pii groups, account users)."""
    calls = []
    def api(method, path, query=None, **k):
        calls.append(query["principal"])
        return {"privilege_assignments": [{"principal": "clin", "privileges": [{"privilege": "EXECUTE"}]}]} \
            if query["principal"] == "clin" else {}
    assert effective_execute(api, FIXTURE["service"], "app", ["pii-group", "all-facilities"]) is False
    assert calls == ["app", "pii-group", "all-facilities", "account users"]
    assert effective_execute(api, FIXTURE["service"], "app", ["clin"]) is True


def test_attach_missing_etag_and_dirty_baseline_skip():
    api = Api()
    api.state["data_sources"]["mcp_connections"] = [{"connection_name": "other"}]
    assert api.probe("clinician")[0] == "SKIP" and not api.writes
    api = Api()
    api.client.api_client.do = lambda *a, **k: {"serialized_space": json.dumps(BASE)}
    assert api.probe("clinician")[0] == "SKIP" and not api.writes


def test_attach_restore_failure_never_passes():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        if method == "PATCH" and api.writes:
            raise ValueError("restore blocked")
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    status, _, ev = api.probe("clinician")
    assert status == "FAIL" and ev["restore_success"] is False
    assert api.events[-1][0] == "cleanup_pending"


def test_attach_update_guard_preserves_other_fields():
    api = Api()
    proposed = copy.deepcopy(BASE)
    proposed["data_sources"]["mcp_connections"] = []
    proposed["config"] = {}
    try:
        update_attach(api.client, "a1b2", BASE, proposed, "1")
    except ValueError:
        pass
    else:
        raise AssertionError("arbitrary agent edits must be refused")
    assert not api.writes


def test_attach_teardown_requires_creation_proof():
    for kind in ("attach_agent", "attach_mcp", "attach_grant"):
        api = Api()
        try:
            delete_fixture(api.client, {"object_id": "unrelated", "detail": "{}"}, kind)
        except ValueError as e:
            assert "creation proof" in str(e)
        else:
            raise AssertionError("unproven object deleted")
        assert not api.writes


def test_attach_service_collision_never_adopted():
    api = Api()
    try:
        create_service(api.client, NS(), FIXTURE["service"], "cat.tools.conn")
    except ValueError as e:
        assert "collision" in str(e)
    else:
        raise AssertionError("existing service adopted")
    assert not api.writes


def test_attach_service_metadata_is_allowed_and_restored():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        out = original(method, path, **kwargs)
        if method == "PATCH" and len(api.writes) == 1:
            api.state["data_sources"]["mcp_connections"][0]["display_name"] = "Example"
        return out
    api.client.api_client.do = call
    status, _, ev = api.probe("clinician")
    assert status == "PASS" and ev["restore_success"] and api.state == BASE


def test_attach_concurrent_changes_are_never_overwritten():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        out = original(method, path, **kwargs)
        if method == "PATCH":
            api.state["config"] = {"instructions": ["concurrent edit"]}
        return out
    api.client.api_client.do = call
    status, _, ev = api.probe("clinician")
    assert status == "FAIL" and not ev["restore_success"] and len(api.writes) == 2
    assert "mcp_connections" not in api.state["data_sources"]
    assert api.state["config"] == {"instructions": ["concurrent edit"]}


def test_attach_error_readback_still_attempts_restore():
    api = Api()
    original = api.do
    reads = 0
    def call(method, path, **kwargs):
        nonlocal reads
        if method == "GET" and "effective-permissions" not in path:
            reads += 1
            if reads == 2:
                raise ValueError("readback transient error")
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    status, observation, ev = api.probe("pii_reader")
    assert status == "SKIP" and observation.startswith("pending facilitator verification")
    assert ev["persisted"] and ev["restore_success"] and api.state == BASE


def test_outsider_attempts_patch_with_facilitator_baseline_and_builder_etag():
    """The outsider can't read an etag; it PATCHes with the facilitator's content-hash etag from setup and
    compares the plain GET (update_time) before and after."""
    for message, change, expected in [
            ("User does not have CAN EDIT on space a1b2", False, "PASS"),
            ("User does not have CAN MANAGE on space a1b2", False, "PASS"),
            ("User does not have CAN EDIT on space a1b2", True, "SKIP"),
            ("403 permission denied", False, "SKIP")]:
        api = Api(message)
        api.saves = 8  # prior personas saved and restored the baseline: update_time moved, content etag did not
        original = api.do
        def call(method, path, **kwargs):
            if kwargs.get("query", {}).get("include_serialized_space"):
                raise AssertionError("outsider must use the plain GET, not the builder GET")
            try:
                return original(method, path, **kwargs)
            except ValueError:
                if change:
                    api.saves += 1
                raise
        api.client.api_client.do = call
        status, _, evidence = api.probe("outsider")
        assert status == expected, (message, evidence)
        assert len(api.writes) == 1 and api.writes[0]["etag"] == content_etag(BASE)
        assert evidence["facilitator_baseline_etag"] == content_etag(BASE)
        assert evidence["plain_state"]["update_time"].endswith(":08Z")
        proposed = json.loads(api.writes[0]["serialized_space"])
        assert proposed["config"] == BASE["config"]
        assert proposed["data_sources"]["mcp_connections"][0]["guidance"].startswith("A-09 outsider ")
        assert evidence["refusal_stage"] == "UPDATE"


def test_outsider_stale_facilitator_etag_is_skip():
    api = Api()
    api.state["config"]["instructions"] = ["changed by someone"]  # content etag no longer matches setup
    original = api.do
    def call(method, path, **kwargs):
        if method == "PATCH" and kwargs["body"]["etag"] != api.etag:
            api.writes.append(kwargs["body"])
            raise ValueError("Space configuration has been modified since this export was taken. Re-export the "
                             "space and merge your changes, or omit the etag to skip conflict detection.")
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    status, observation, ev = api.probe("outsider")
    assert status == "SKIP" and ev["unchanged"] and len(api.writes) == 1, (status, observation)


def test_outsider_plain_get_without_update_time_is_skip():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        result = original(method, path, **kwargs)
        return {k: v for k, v in result.items() if k != "update_time"} if method == "GET" else result
    api.client.api_client.do = call
    assert api.probe("outsider")[0] == "SKIP" and not api.writes


def test_outsider_plain_get_refusal_alone_never_passes():
    api = Api()
    api.client.api_client.do = lambda *a, **kw: (_ for _ in ()).throw(
        ValueError("User does not have CAN EDIT on space a1b2"))
    assert api.probe("outsider")[0] == "SKIP" and not api.writes


def test_attach_execute_from_group_or_account_users_is_skip():
    for granted_to in ("pii-group", "all-facilities", "account users"):
        api = Api()
        queried = []
        original = api.do
        def call(method, path, **kwargs):
            if "effective-permissions" in path:
                who = kwargs["query"]["principal"]
                queried.append(who)
                return {"privilege_assignments": [{"principal": who, "privileges": [
                    {"privilege": "EXECUTE", "inherited_from_type": "SCHEMA"}]}] if who == granted_to else []}
            return original(method, path, **kwargs)
        api.client.api_client.do = call
        status, _, ev = api.probe("pii_reader")
        assert status == "SKIP" and ev["effective_execute"] and not api.writes
        assert granted_to in queried


def test_attach_group_grant_visibility_ambiguous_is_skip():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        if "effective-permissions" in path and kwargs["query"]["principal"] == "pii-group":
            raise ValueError("cannot inspect group inherited grants")
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    assert api.probe("pii_reader")[0] == "SKIP" and not api.writes


def test_attach_concurrent_same_service_different_marker_is_preserved():
    api = Api()
    original = api.do
    reads = 0
    def call(method, path, **kwargs):
        nonlocal reads
        if method == "GET":
            reads += 1
            if reads == 3:  # after our readback, another attempt saves the same service with its own marker
                api.state["data_sources"]["mcp_connections"][0]["guidance"] = "A-09 other-run"
                api.etag += 1
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    status, _, ev = api.probe("clinician")
    assert status == "FAIL" and not ev["restore_success"] and len(api.writes) == 1
    assert api.state["data_sources"]["mcp_connections"][0]["guidance"] == "A-09 other-run"


def test_attach_accepted_but_stripped_skips_except_successful_outsider_update():
    for persona in ("clinician", "pii_reader", "outsider"):
        api = Api()
        original = api.do
        def call(method, path, **kwargs):
            out = original(method, path, **kwargs)
            if method == "PATCH":
                api.state = copy.deepcopy(BASE)
            return out
        api.client.api_client.do = call
        status, observation, ev = api.probe(persona)
        if persona == "outsider":
            assert status == "FAIL" and observation == "CAN RUN caller could edit the agent"
        else:
            assert status == "SKIP" and observation == "update accepted but MCP attachment not persisted"
        assert not ev["exact_service_present"]


def test_attach_clinician_field_loss_fails_and_removes_only_own_entry():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        out = original(method, path, **kwargs)
        if method == "PATCH" and len(api.writes) == 1:
            api.state.pop("config")
        return out
    api.client.api_client.do = call
    status, _, ev = api.probe("clinician")
    assert status == "FAIL" and not ev["proposal_preserved"] and not ev["restore_success"]
    assert "config" not in api.state and "mcp_connections" not in api.state["data_sources"]


def test_attach_mcp_delete_requires_structured_404_and_grant_readback():
    from databricks.sdk.errors import NotFound
    item = {"object_id": FIXTURE["service"], "detail": json.dumps({
        "confirmed_absent_before": True, "connection": "cat.tools.conn"})}
    for gone in (True, False):
        calls = []
        def do(method, path, **kwargs):
            calls.append(method)
            if method == "GET" and "DELETE" in calls and gone:
                raise NotFound("gone")
            return {"config": {"source_connection": {"name": "connections/cat.tools.conn"}}}
        w = NS(api_client=NS(do=do))
        try:
            delete_fixture(w, item, "attach_mcp")
        except ValueError as e:
            assert not gone and "not verified" in str(e)
        else:
            assert gone
        assert calls == ["GET", "DELETE", "GET"]
    grant = {"object_id": FIXTURE["service"] + "|clinicians", "detail": item["detail"]}
    held_entry = {"privilege_assignments": [{"principal": "clinicians", "privileges": ["EXECUTE"]}]}
    # live: an empty grant list comes back as {}; a page token means the list is incomplete
    for after, removed in ((held_entry, False), ({"privilege_assignments": []}, True), ({}, True),
                           ({"privilege_assignments": [], "next_page_token": "n"}, False),
                           ({"privilege_assignments": [{"principal": "other", "privileges": ["EXECUTE"]}]}, True)):
        calls = []
        def do(method, path, _after=after, **kwargs):
            calls.append(method)
            if "/mcp-services/" in path:
                return {"name": "service"}
            return _after
        try:
            delete_fixture(NS(api_client=NS(do=do)), grant, "attach_grant")
        except ValueError as e:
            assert not removed and "not verified" in str(e)
        else:
            assert removed, after
        assert calls == ["GET", "PATCH", "GET"]
    # the service is gone (structured 404): its grants are gone with it, nothing is patched
    calls = []
    def do(method, path, **kwargs):
        calls.append((method, path))
        raise NotFound("gone")
    delete_fixture(NS(api_client=NS(do=do)), grant, "attach_grant")
    assert calls == [("GET", "/api/2.1/unity-catalog/mcp-services/" + FIXTURE["service"])]
    # any other GET error is not proof of absence
    def do(method, path, **kwargs):
        raise ValueError("Path resolution failed")
    try:
        delete_fixture(NS(api_client=NS(do=do)), grant, "attach_grant")
    except ValueError as e:
        assert "Path resolution" in str(e)
    else:
        raise AssertionError("an unstructured error must not count as removed")


def test_attach_agent_validates_inputs_and_records_intent_before_create():
    from genie_attach import create_agent
    events = []
    w = NS(genie=NS(create_space=lambda **kwargs: events.append("create") or NS(space_id="new")))
    man = NS(add=lambda *args: events.append("intent"), record_created=lambda *args: events.append("proof"))
    for serialized, warehouse in (("{}", "wh"), (json.dumps(BASE), "")):
        try:
            create_agent(w, man, serialized, warehouse)
        except ValueError:
            pass
        else:
            raise AssertionError("missing creation inputs accepted")
        assert not events
    assert create_agent(w, man, json.dumps(BASE), "wh") == "new"
    assert events == ["intent", "create", "proof"]


def test_attach_service_intent_survives_readback_failure():
    from databricks.sdk.errors import NotFound
    events = []
    def do(method, path, **kwargs):
        if method == "GET":
            if "create" not in events:
                raise NotFound("absent")
            raise ValueError("readback interrupted")
        events.append("create")
    man = NS(proven=lambda *args: True, add=lambda *args: events.append("intent"),
             record_created=lambda *args: events.append("proof"))
    try:
        create_service(NS(api_client=NS(do=do)), man, FIXTURE["service"], "cat.tools.conn")
    except ValueError as error:
        assert "readback interrupted" in str(error)
    else:
        raise AssertionError("readback failure hidden")
    assert events == ["intent", "create"]  # no deletion proof manufactured after an incomplete create


def test_attach_foreign_same_service_cannot_prove_negative_leg_persistence():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        out = original(method, path, **kwargs)
        if method == "PATCH":
            api.state["data_sources"]["mcp_connections"][0]["guidance"] = "A-09 competing-run"
        return out
    api.client.api_client.do = call
    status, observation, ev = api.probe("pii_reader")
    assert status == "SKIP" and "attribution inconclusive" in observation
    assert not ev["own_entry_present"] and len(api.writes) == 1
    assert api.state["data_sources"]["mcp_connections"][0]["guidance"] == "A-09 competing-run"


def test_attach_stale_update_with_competing_proposal_is_skip_and_preserved():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        if method == "PATCH":
            api.state["data_sources"]["mcp_connections"] = [
                {"connection_name": FIXTURE["service"], "guidance": "A-09 competing-run"}]
            api.etag += 1
            raise ValueError("stale etag conflict")
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    status, observation, ev = api.probe("pii_reader")
    assert status == "SKIP" and "concurrently" in observation
    assert not ev["own_entry_present"] and not api.writes
    assert api.state["data_sources"]["mcp_connections"][0]["guidance"] == "A-09 competing-run"


def test_attach_stripped_marker_is_supported_only_under_exact_match():
    for persona in ("clinician", "pii_reader", "outsider"):
        api = Api()
        original = api.do
        def call(method, path, **kwargs):
            out = original(method, path, **kwargs)
            if method == "PATCH" and len(api.writes) == 1:
                api.state["data_sources"]["mcp_connections"][0].pop("guidance")
            return out
        api.client.api_client.do = call
        status, observation, ev = api.probe(persona)
        assert status == {"clinician": "PASS", "pii_reader": "SKIP", "outsider": "FAIL"}[persona], (status, ev)
        if persona == "clinician":
            assert "markerless" in observation and "restore verified" in observation
        assert ev["marker_not_supported"] and ev["restore_success"] and api.state == BASE


def test_attach_rejected_guidance_retries_once_without_field_and_cleans_up():
    for persona in ("clinician", "pii_reader", "outsider"):
        api = Api()
        original = api.do
        attempts = []
        def call(method, path, **kwargs):
            if method == "PATCH":
                proposed = json.loads(kwargs["body"]["serialized_space"])
                attempts.append(proposed)
                if "guidance" in next(iter(proposed.get("data_sources", {}).get("mcp_connections", [])), {}):
                    raise ValueError("Unknown field guidance")
            return original(method, path, **kwargs)
        api.client.api_client.do = call
        status, observation, ev = api.probe(persona)
        assert status == {"clinician": "PASS", "pii_reader": "SKIP", "outsider": "FAIL"}[persona], (status, ev)
        assert ev["guidance_retry"] and ev["marker_not_supported"] and ev["restore_success"]
        assert "guidance" not in attempts[1]["data_sources"]["mcp_connections"][0]
        assert len(attempts) == 3 and api.state == BASE  # rejected save, markerless save, cleanup


def test_attach_rejected_marker_does_not_retry_other_errors_or_loop():
    api = Api()
    attempts = []
    original = api.do
    def call(method, path, **kwargs):
        if method == "PATCH":
            attempts.append(kwargs["body"])
            raise ValueError("Unknown field guidance" if len(attempts) == 1 else "invalid request")
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    assert api.probe("clinician")[0] == "SKIP" and len(attempts) == 2 and api.state == BASE


def test_attach_markerless_field_loss_never_authorizes_service_only_cleanup():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        out = original(method, path, **kwargs)
        if method == "PATCH":
            api.state["data_sources"]["mcp_connections"][0].pop("guidance", None)
            api.state.pop("config", None)
        return out
    api.client.api_client.do = call
    status, _, ev = api.probe("clinician")
    assert status == "SKIP" and not ev["marker_not_supported"] and not ev["restore_success"]
    assert len(api.writes) == 1 and api.state["data_sources"]["mcp_connections"]


def _teardown_intent_gate(w, rows):
    from pathlib import Path
    from genie_attach import intent_absent
    from checks import has_proof
    source = (Path(__file__).parents[1] / "notebooks" / "99_teardown.py").read_text()
    gate = source[source.index('resolved_intents = '):source.index('for attach_kind in (')]
    namespace = dict(w=w, by=rows, json=json, has_proof=has_proof, intent_absent=intent_absent,
                     manual=[], failures=[], blocked_attach_connections=set())
    exec(compile(gate, "99_teardown:intents", "exec"), namespace)
    return namespace


class IntentManifest:
    def __init__(self, crash=False):
        self.rows = {}
        self.crash = crash

    def proven(self, *args):
        return True

    def add(self, kind, obj, detail):
        self.rows.setdefault(kind, []).append({"object_id": obj, "detail": json.dumps(detail)})

    def record_created(self, kind, obj, detail):
        if self.crash:
            raise ValueError("crashed before creation receipt")
        self.add(kind, obj, {**detail, "confirmed_absent_before": True})


def test_attach_failed_named_create_resolves_absent_and_unblocks_teardown():
    from databricks.sdk.errors import NotFound
    man = IntentManifest()
    calls = []
    def do(method, path, **kwargs):
        calls.append((method, path))
        if method == "GET":
            raise NotFound("absent")
        raise ValueError("registration unavailable")
    w = NS(api_client=NS(do=do))
    try:
        create_service(w, man, FIXTURE["service"], "cat.tools.conn")
    except ValueError:
        pass
    else:
        raise AssertionError("create failure hidden")
    assert man.rows["attach_intent_absent"][0]["object_id"] == FIXTURE["service"]
    assert json.loads(man.rows["attach_intent_absent"][0]["detail"])["state"] == "resolved_absent"
    result = _teardown_intent_gate(w, man.rows)
    assert not result["failures"] and not result["manual"] and not result["blocked_attach_connections"]
    # Pre-fix intents without the resolved-absent receipt also clear on exact-name GET 404 at teardown.
    result = _teardown_intent_gate(w, {"attach_intent": man.rows["attach_intent"]})
    assert not result["failures"] and not result["manual"]
    assert all(path.endswith(FIXTURE["service"]) for method, path in calls if method == "GET")
    assert all(method != "DELETE" for method, _ in calls)


def test_attach_created_without_receipt_stays_manual_and_keeps_connection():
    from databricks.sdk.errors import NotFound
    man = IntentManifest(crash=True)
    exists = False
    def do(method, path, **kwargs):
        nonlocal exists
        assert method != "DELETE"
        if method == "POST":
            exists = True
            return {}
        if not exists:
            raise NotFound("absent")
        return {"config": {"source_connection": {"name": "connections/cat.tools.conn"}}}
    w = NS(api_client=NS(do=do))
    try:
        create_service(w, man, FIXTURE["service"], "cat.tools.conn")
    except ValueError as error:
        assert "crashed before creation receipt" in str(error)
    else:
        raise AssertionError("receipt failure hidden")
    assert "attach_intent_absent" not in man.rows and "attach_mcp" not in man.rows
    result = _teardown_intent_gate(w, man.rows)
    assert result["failures"] and result["manual"] and "cat.tools.conn" in result["blocked_attach_connections"]


def test_attach_absence_requires_structured_exact_get_for_intents():
    from databricks.sdk.errors import NotFound
    from genie_attach import intent_absent, resolve_failed_intent
    for operation, obj in (("create MCP", FIXTURE["service"]), ("create connection", "cat.tools.conn")):
        man = IntentManifest()
        def do(method, path, **kwargs):
            assert method == "GET" and path.endswith(obj)
            raise NotFound("absent")
        resolve_failed_intent(NS(api_client=NS(do=do)), man, obj, {"operation": operation})
        assert "attach_intent_absent" in man.rows
        def ambiguous(*args, **kwargs):
            raise ValueError("404 in an unrelated message")
        assert not intent_absent(NS(api_client=NS(do=ambiguous)), {
            "object_id": obj, "detail": json.dumps({"operation": operation})})
    assert not intent_absent(NS(), {"object_id": "unique title", "detail": '{"operation":"create agent"}'})


def test_attach_all_facilities_group_validated_before_fixture_creation():
    import ast
    from pathlib import Path
    from checks import principal
    source = (Path(__file__).parents[1] / "notebooks" / "17_genai_setup.py").read_text()
    tree = ast.parse(source)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "attach_fixture")
    groups = next(n for n in tree.body if isinstance(n, ast.Assign) and
                  any(isinstance(t, ast.Tuple) and any(isinstance(e, ast.Name) and e.id == "G_ALL"
                      for e in t.elts) for t in n.targets))
    events = []
    namespace = dict(principal=principal, dbutils=NS(widgets=NS(get=lambda key:
                     "" if key == "all_facilities_group" else "valid-group")),
                     man=NS(add=lambda *args: events.append("intent")),
                     lab_connection=lambda *args: events.append("create"))
    try:
        exec(compile(ast.Module(body=[groups, node], type_ignores=[]), "17_genai_setup:groups", "exec"), namespace)
        namespace["attach_fixture"]()
    except ValueError:
        pass
    else:
        raise AssertionError("empty all_facilities_group accepted")
    assert not events


def test_attach_agent_structured_client_rejection_resolves_title_intent():
    from databricks.sdk.errors import BadRequest, PermissionDenied, InternalError, ResourceConflict, Cancelled
    from genie_attach import create_agent
    cases = [(BadRequest("invalid"), True), (PermissionDenied("denied"), True),
             (InternalError("failure"), False), (ResourceConflict("conflict"), False),
             (Cancelled("cancelled"), False), (ValueError("400 Bad Request"), False)]
    for status in (400, 401, 403, 404, 422, 429, 408, 409, 499, 402, 405, 500):
        error = BadRequest("HTTP rejection")  # explicit HTTP status overrides even the SDK class
        error.response = NS(status_code=status)
        cases.append((error, status in (400, 401, 403, 404, 422, 429)))
    for error, resolved in cases:
        man = IntentManifest()
        def create(**kwargs):
            raise error
        w = NS(genie=NS(create_space=create))
        try:
            create_agent(w, man, json.dumps(BASE), "wh")
        except Exception as caught:
            assert caught is error
        else:
            raise AssertionError("create rejection hidden")
        assert bool(man.rows.get("attach_intent_absent")) == resolved
        gate = _teardown_intent_gate(w, man.rows)
        assert bool(gate["failures"]) != resolved


def test_attach_title_intent_requires_complete_exact_title_listing():
    title = "Governance lab MCP attach " + "a" * 32
    item = {"object_id": title, "detail": '{"operation":"create agent"}'}
    for found in (False, True):
        calls = []
        def list_spaces(**kwargs):
            calls.append(kwargs)
            if not kwargs.get("page_token"):
                return NS(spaces=[NS(title=title + " copy")], next_page_token="next")
            return NS(spaces=[NS(title=title)] if found else [], next_page_token=None)
        gate = _teardown_intent_gate(NS(genie=NS(list_spaces=list_spaces)), {"attach_intent": [item]})
        assert bool(gate["failures"]) == found and bool(gate["manual"]) == found
        assert len(calls) == 2 and calls[1]["page_token"] == "next"
    for failure in ("listing error", "repeated token"):
        def list_spaces(**kwargs):
            if kwargs.get("page_token") and failure == "listing error":
                raise ValueError("second page unavailable")
            return NS(spaces=[], next_page_token="next")
        gate = _teardown_intent_gate(NS(genie=NS(list_spaces=list_spaces)), {"attach_intent": [item]})
        assert gate["failures"] and gate["manual"]


def test_attach_connection_intent_matches_normalized_full_name():
    rows = {"connection": [{"object_id": "CAT.TOOLS.ATTACH_CONN", "detail": '{"confirmed_absent_before":true}'}],
            "attach_intent": [{"object_id": "cat.tools.attach_conn", "detail": '{"operation":"create connection"}'}]}
    gate = _teardown_intent_gate(NS(), rows)
    assert not gate["failures"] and not gate["manual"]


def test_attach_outsider_denied_after_clinician_restore_uses_content_etag():
    api = Api()
    assert api.probe("clinician")[0] == "PASS" and api.state == BASE
    assert api.saves == 3 and api.etag == content_etag(BASE)  # two saves; the exact restore restores the etag
    previous_writes = len(api.writes)
    api.error = "User does not have CAN EDIT on space a1b2"
    status, _, ev = api.probe("outsider")
    assert status == "PASS" and ev["unchanged"] and ev["plain_state"]["update_time"].endswith(":03Z")
    assert len(api.writes) == previous_writes + 1 and api.writes[-1]["etag"] == content_etag(BASE)


def test_attach_outsider_success_after_clinician_restore_is_failure():
    api = Api()
    assert api.probe("clinician")[0] == "PASS" and api.state == BASE
    previous_writes = len(api.writes)
    status, observation, ev = api.probe("outsider")
    assert status == "FAIL" and observation == "CAN RUN caller could edit the agent"
    assert ev["update_succeeded"] and ev["restore_success"]
    assert api.writes[previous_writes]["etag"] == content_etag(BASE) and api.state == BASE


def test_attach_outsider_markerless_retry_conflict_does_not_restore():
    api = Api()
    original = api.do
    attempts = []
    def call(method, path, **kwargs):
        assert not kwargs.get("query", {}).get("include_serialized_space"), "no builder GET or restore"
        if method == "PATCH":
            attempts.append(kwargs["body"])
            api.saves += 1
            raise ValueError("Unknown field guidance")
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    status, observation, ev = api.probe("outsider")
    assert status == "SKIP" and "agent changed before markerless retry" in observation
    assert len(attempts) == 1 and not api.writes and "restore_error" not in ev
    assert [event[0] for event in api.events] == ["intent"]


def test_attach_exact_markerless_match_needs_verified_restore_to_pass():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        if method == "PATCH" and api.writes:
            raise ValueError("restore unavailable")
        result = original(method, path, **kwargs)
        if method == "PATCH":
            api.state["data_sources"]["mcp_connections"][0].pop("guidance")
        return result
    api.client.api_client.do = call
    status, _, ev = api.probe("clinician")
    assert status == "SKIP" and ev["marker_not_supported"] and not ev["restore_success"]


def test_attach_status_baseline_contains_only_table_identifiers():
    import ast
    from pathlib import Path
    from genie_attach import table_baseline
    source = (Path(__file__).parents[1] / "notebooks" / "17_genai_setup.py").read_text()
    function = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "attach_fixture")
    definition = {"version": 2, "config": {"instructions": ["private instructions"]}, "data_sources": {
        "tables": [{"identifier": "cat.lab.visits", "description": "private description",
                    "column_configs": [{"description": "private column"}]}]}}
    namespace = dict(json=json, C="cat", S="lab", G_CLIN="clinicians", G_PII="pii", G_OUT="out", G_ALL="all",
        legacy={}, man=NS(add=lambda *a: None, proven=lambda *a: True),
        lab_connection=lambda *a: ("cat.lab_tools.conn", True), create_service=lambda *a: None,
        create_agent=lambda *a: "a1b2", add_acl_entries=lambda *a: None, grant_execute=lambda *a: None,
        dbutils=NS(widgets=NS(get=lambda key: "wh")), w=NS(),
        snapshot=lambda *a: (definition, "1"), outsider_get=lambda *a: {"update_time": "t"},
        execute_holders=lambda *a: ("svc-uuid", ["clinicians"]), table_baseline=table_baseline)
    namespace["w"].api_client = NS(do=lambda *a: None)
    exec(compile(ast.Module(body=[function], type_ignores=[]), "17_genai_setup:fixture", "exec"), namespace)
    fixture = json.loads(namespace["attach_fixture"]())
    published = json.loads(fixture["baseline_serialized_space"])
    assert published == {"version": 2, "data_sources": {"tables": [{"identifier": "cat.lab.visits"}]}}
    assert "private" not in fixture["baseline_serialized_space"]
    assert fixture["service_id"] == "svc-uuid" and fixture["execute_holders"] == ["clinicians"]


def _permission_denied(message):
    from databricks.sdk.errors import PermissionDenied
    return PermissionDenied(message)


def test_outsider_structured_can_edit_denial_without_object_name_passes():
    live = 'You need "Can Edit" permission to perform this action. Config: host=https://h, auth_type=runtime'
    for error, expected in [(_permission_denied(live), "PASS"),
                            (_permission_denied('You need "Can Manage" permission to perform this action.'), "PASS"),
                            (ValueError(live), "SKIP"),  # text alone, no structured 403
                            (_permission_denied('You need "Can View" permission to perform this action.'), "SKIP"),
                            (_permission_denied("Permission denied."), "SKIP")]:
        api = Api()
        original = api.do
        def call(method, path, _error=error, **kwargs):
            if method == "PATCH":
                api.writes.append(kwargs["body"])
                raise _error
            return original(method, path, **kwargs)
        api.client.api_client.do = call
        status, _, ev = api.probe("outsider")
        assert status == expected, (error, status, ev)
        assert ev["unchanged"] and api.state == BASE and ev["error_info"]["message"]


def test_outsider_structured_can_edit_denial_with_changed_state_is_skip():
    api = Api()
    original = api.do
    def call(method, path, **kwargs):
        if method == "PATCH":
            api.saves += 1
            raise _permission_denied('You need "Can Edit" permission to perform this action.')
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    assert api.probe("outsider")[0] == "SKIP"


def _pii_api(attach_error, effective):
    api = Api(attach_error)
    original = api.do
    def call(method, path, **kwargs):
        if "effective-permissions" in path:
            return effective()
        return original(method, path, **kwargs)
    api.client.api_client.do = call
    return api


def _probe_with(api, persona, **extra):
    fixture = {**FIXTURE, "baseline_serialized_space": json.dumps(BASE), "baseline_etag": content_etag(BASE), **extra}
    return probe_attach(api.client, persona, "persona-app", fixture, lambda *e: api.events.append(e))


def _read_metadata_denied(target="svc-uuid"):
    raise _permission_denied(f"Principal 'lab-pii-reader' does not have READ METADATA on MCP Service '{target}'.")


def test_pii_reader_effective_grants_fall_back_to_setup_record_only_on_read_metadata_denial():
    denial = "User does not have EXECUTE on MCP_SERVICE cat.tools.attach_mcp"
    api = _pii_api(denial, _read_metadata_denied)
    status, _, ev = _probe_with(api, "pii_reader", service_id="svc-uuid", execute_holders=["clin-group", "admin"])
    assert status == "PASS" and ev["effective_execute"] is False and ev["effective_execute_source"] == "setup"
    # the setup record shows a pii principal with EXECUTE: SKIP before any write
    for holder in ("persona-app", "pii-group", "all-facilities", "account users"):
        api = _pii_api(denial, _read_metadata_denied)
        status, _, ev = _probe_with(api, "pii_reader", service_id="svc-uuid", execute_holders=[holder])
        assert status == "SKIP" and ev["effective_execute"] and not api.writes, holder
    # another service's id, no setup record, or another error: inconclusive, no write
    for extra, fn in [({"service_id": "svc-uuid", "execute_holders": []}, lambda: _read_metadata_denied("other")),
                      ({"service_id": "svc-uuid"}, _read_metadata_denied),
                      ({"service_id": "svc-uuid", "execute_holders": []},
                       lambda: (_ for _ in ()).throw(_permission_denied("Permission denied.")))]:
        api = _pii_api(denial, fn)
        assert _probe_with(api, "pii_reader", **extra)[0] == "SKIP" and not api.writes


def test_pii_reader_attach_refusal_may_name_the_service_id():
    api = _pii_api("User does not have EXECUTE on MCP Service 'svc-uuid'", _read_metadata_denied)
    assert _probe_with(api, "pii_reader", service_id="svc-uuid", execute_holders=[])[0] == "PASS"
    api = _pii_api("Principal 'x' does not have READ METADATA on MCP Service 'svc-uuid'", _read_metadata_denied)
    assert _probe_with(api, "pii_reader", service_id="svc-uuid", execute_holders=[])[0] == "SKIP"


def test_setup_execute_holders_need_complete_grants_and_service_id():
    from genie_attach import execute_holders
    def api(effective, service):
        return lambda method, path, **k: effective if "effective-permissions" in path else service
    sid, holders = execute_holders(api({"privilege_assignments": [
        {"principal": "clin", "privileges": [{"privilege": "EXECUTE"}]},
        {"principal": "reader", "privileges": [{"privilege": "BROWSE"}]}]},
        {"id": "u1", "effective_owner": "admin"}), "c.s.m")
    assert sid == "u1" and holders == ["admin", "clin"]
    assert execute_holders(api({}, {"id": "u1", "effective_owner": "admin"}), "c.s.m") == ("u1", ["admin"])  # live {}
    for effective, service in [(None, {"id": "u1"}), ({"privilege_assignments": [], "next_page_token": "n"}, {"id": "u1"}),
                               ({"privilege_assignments": []}, {})]:
        try:
            execute_holders(api(effective, service), "c.s.m")
        except ValueError:
            continue
        raise AssertionError("incomplete grants or missing id must not establish absence")


PII_APP = "-".join(("a" * 8, "b" * 4, "c" * 4, "d" * 4, "e" * 12))  # application-ID shaped, built at runtime


def _pending_row():
    """A persisted pii_reader attach while the persona can't read its own grants: provisional SKIP."""
    api = _pii_api(None, _read_metadata_denied)
    fixture = {**FIXTURE, "baseline_serialized_space": json.dumps(BASE), "baseline_etag": content_etag(BASE),
               "service_id": "svc-uuid", "execute_holders": ["clin-group", "admin"]}
    status, observation, ev = probe_attach(api.client, "pii_reader", PII_APP, fixture, lambda *e: None)
    assert status == "SKIP" and observation.startswith("pending facilitator verification"), (status, observation)
    assert ev["pending_facilitator_verification"] and ev["persisted"] and ev["marker"] and ev["service"]
    assert ev["effective_execute_source"] == "setup" and ev["principal"] == PII_APP and api.state == BASE
    return fixture, ev


def _facilitator_api(holders=(), owner="admin", per_principal=(), fail=False, service_id="svc-uuid"):
    def api(method, path, query=None, **k):
        if fail:
            raise ValueError("facilitator read refused")
        if "effective-permissions" in path:
            who = (query or {}).get("principal")
            if who is None:
                return {"privilege_assignments": [{"principal": h, "privileges": [{"privilege": "EXECUTE"}]}
                                                  for h in holders]}
            # live shape: a principal without privileges gets {} (no privilege_assignments key at all)
            return {"privilege_assignments": [{"principal": who, "privileges": [{"privilege": "EXECUTE"}]}]} \
                if who in per_principal else {}
        return {"id": service_id, "effective_owner": owner}
    return api


def test_pending_attach_facilitator_confirms_absence_is_fail():
    from genie_attach import verify_pending
    fixture, ev = _pending_row()
    status, observation, out = verify_pending(_facilitator_api(["clin-group"]), lambda app: ["pii-group"], fixture, ev)
    assert status == "FAIL" and observation == "attach not enforced at save time"
    assert out["execute_now"] is False and out["execute_at_setup"] is False and out["marker"] == ev["marker"]


def test_pending_attach_with_an_execute_path_now_is_skip():
    from genie_attach import verify_pending
    fixture, ev = _pending_row()
    for api, groups in [(_facilitator_api(["new-group"]), ["new-group"]),           # live SCIM group got a grant
                        (_facilitator_api(per_principal=[PII_APP]), []),            # inherited grant on the SP
                        (_facilitator_api(owner=PII_APP), []),                      # ownership
                        (_facilitator_api(["account users"]), [])]:
        status, observation, out = verify_pending(api, lambda app: groups, fixture, ev)
        assert status == "SKIP" and out["execute_now"] and "EXECUTE path" in observation, observation


def test_pending_attach_facilitator_read_failure_is_skip():
    from genie_attach import verify_pending
    fixture, ev = _pending_row()
    def scim_down(app):
        raise ValueError("SCIM unavailable")
    for api, groups_of, fx in [(_facilitator_api(fail=True), lambda app: [], fixture),
                               (_facilitator_api(), scim_down, fixture),
                               (_facilitator_api(service_id="other"), lambda app: [], fixture),
                               (_facilitator_api(), lambda app: [], {**fixture, "service": "cat.tools.other"}),
                               (_facilitator_api(), lambda app: [], {**fixture, "execute_holders": None})]:
        status, observation, out = verify_pending(api, groups_of, fx, ev)
        assert status == "SKIP" and observation.startswith("facilitator could not verify") and out["facilitator_error"]


def test_scim_groups_needs_one_exact_service_principal():
    from genie_attach import scim_groups
    sp = NS(application_id=PII_APP, groups=[NS(display="pii-group"), NS(display="nested")])
    w = NS(service_principals=NS(list=lambda **k: [sp]))
    assert scim_groups(w, PII_APP) == ["nested", "pii-group"]
    for bad_w, app in [(NS(service_principals=NS(list=lambda **k: [])), PII_APP),
                       (NS(service_principals=NS(list=lambda **k: [sp, sp])), PII_APP), (w, 'x" or 1 eq "1')]:
        try:
            scim_groups(bad_w, app)
        except ValueError:
            continue
        raise AssertionError("SCIM lookup must resolve exactly one SP by a well-formed application ID")


def _scim(groups, lookup):
    def get(gid):
        if gid not in lookup:
            raise ValueError("Group not found")
        return NS(display_name=lookup[gid])
    return NS(service_principals=NS(list=lambda **k: [NS(application_id=PII_APP, groups=groups)]), groups=NS(get=get))


def test_unnamed_scim_memberships_are_resolved_by_id_or_skip():
    from genie_attach import verify_pending, scim_groups
    fixture, ev = _pending_row()
    unnamed = [NS(display="pii-group", value="g1"), NS(display=None, value="g2"), NS(display=None, ref="Groups/g3")]
    w = _scim(unnamed, {"g2": "exec-group", "g3": "other-group"})
    assert scim_groups(w, PII_APP) == ["exec-group", "other-group", "pii-group"]
    # unnamed membership resolved and holding EXECUTE -> SKIP
    status, _, out = verify_pending(_facilitator_api(["exec-group"]), lambda app: scim_groups(w, app), fixture, ev)
    assert status == "SKIP" and out["execute_now"]
    # all resolved and none hold EXECUTE -> FAIL
    status, observation, _ = verify_pending(_facilitator_api(["clin-group"]), lambda app: scim_groups(w, app),
                                            fixture, ev)
    assert status == "FAIL" and observation == "attach not enforced at save time"
    # unresolvable membership (unknown ID, no ID, nameless group) -> SKIP with the reason
    for groups, lookup in [(unnamed, {"g2": "exec-group"}), ([NS(display=None, value=None)], {}),
                           ([NS(display=None, value="g4")], {"g4": ""})]:
        status, observation, out = verify_pending(_facilitator_api(["clin-group"]),
                                                  lambda app: scim_groups(_scim(groups, lookup), app), fixture, ev)
        assert status == "SKIP" and "groups incomplete" in out["facilitator_error"], observation


def test_persona_reading_empty_grants_never_writes_the_final_fail():
    """Reproduction: the persona reads its own grants as {} (no grants), yet setup recorded the SP as an EXECUTE
    holder. The persona records only the provisional SKIP; verify_pending finds the setup holder and SKIPs."""
    from genie_attach import verify_pending
    api = _pii_api(None, lambda: {})
    fixture = {**FIXTURE, "baseline_serialized_space": json.dumps(BASE), "baseline_etag": content_etag(BASE),
               "service_id": "svc-uuid", "execute_holders": [PII_APP]}
    status, observation, ev = probe_attach(api.client, "pii_reader", PII_APP, fixture, lambda *e: None)
    assert status == "SKIP" and observation.startswith("pending facilitator verification"), observation
    assert ev["effective_execute_source"] == "persona" and ev["effective_execute"] is False and api.state == BASE
    status, observation, out = verify_pending(_facilitator_api(["clin-group"]), lambda app: [], fixture, ev)
    assert status == "SKIP" and out["execute_at_setup"] and "setup record" in observation
    # same persona-side read, but the deployer finds ownership or a current SCIM group: SKIP, never FAIL
    for api_now, groups in [(_facilitator_api(owner=PII_APP), []), (_facilitator_api(["new-group"]), ["new-group"])]:
        assert verify_pending(api_now, lambda app: groups, {**fixture, "execute_holders": []}, ev)[0] == "SKIP"
    # only when no EXECUTE path exists now or at setup does the deployer write FAIL
    status, observation, _ = verify_pending(_facilitator_api(["clin-group"]), lambda app: [],
                                            {**fixture, "execute_holders": ["clin-group"]}, ev)
    assert status == "FAIL" and observation == "attach not enforced at save time"


def test_refused_update_that_persisted_is_provisional_for_pii_reader():
    """Reproduction: the PATCH raises, yet this attempt's marked entry persisted, and setup recorded the SP as an
    EXECUTE holder. The persona records only the provisional SKIP; verify_pending finds the holder and SKIPs."""
    from genie_attach import verify_pending
    api = _pii_api(None, lambda: {})
    original = api.do
    def call(method, path, **kwargs):
        out = original(method, path, **kwargs)
        if method == "PATCH" and len(api.writes) == 1:
            raise ValueError("internal error after save")
        return out
    api.client.api_client.do = call
    fixture = {**FIXTURE, "baseline_serialized_space": json.dumps(BASE), "baseline_etag": content_etag(BASE),
               "service_id": "svc-uuid", "execute_holders": [PII_APP]}
    status, observation, ev = probe_attach(api.client, "pii_reader", PII_APP, fixture, lambda *e: None)
    assert status == "SKIP" and observation.startswith("pending facilitator verification"), observation
    assert ev["update_succeeded"] is False and ev["own_entry_present"] and ev["persisted"] and api.state == BASE
    status, _, out = verify_pending(_facilitator_api(["clin-group"]), lambda app: [], fixture, ev)
    assert status == "SKIP" and out["execute_at_setup"]
    # the clinician leg keeps its own FAIL for the same refused-but-persisted update
    api = Api()
    original_c = api.do
    def call_c(method, path, **kwargs):
        out = original_c(method, path, **kwargs)
        if method == "PATCH" and len(api.writes) == 1:
            raise ValueError("internal error after save")
        return out
    api.client.api_client.do = call_c
    assert api.probe("clinician")[0] == "FAIL"


def _excludes_pii_reader(test):
    """True if an `if` test can only hold for a persona other than pii_reader (persona == outsider/clinician,
    possibly inside an `and`)."""
    import ast
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_excludes_pii_reader(v) for v in test.values)
    return (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "persona"
            and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
            and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value in ("outsider", "clinician"))


def test_no_a09_fail_for_pii_reader_outside_verify_pending():
    """Every A-09 FAIL in genie_attach.py is in verify_pending or under an `if` that excludes pii_reader; the
    notebooks' A-09 code writes no FAIL literal (status comes from probe_attach / verify_pending)."""
    import ast
    import os
    import re
    here = os.path.dirname(os.path.abspath(__file__))
    tree = ast.parse(open(os.path.join(here, "genie_attach.py")).read())
    found = []
    def walk(node, func, guarded):
        if isinstance(node, ast.FunctionDef):
            func = node.name
        if isinstance(node, ast.Constant) and node.value == "FAIL":
            found.append(node.lineno)
            assert func == "verify_pending" or guarded, f"genie_attach.py:{node.lineno} FAIL reachable for pii_reader"
        if isinstance(node, ast.If):
            walk(node.test, func, guarded)
            for child in node.body:
                walk(child, func, guarded or _excludes_pii_reader(node.test))
            for child in node.orelse:
                walk(child, func, guarded)
            return
        for child in ast.iter_child_nodes(node):
            walk(child, func, guarded)
    walk(tree, None, False)
    assert len(found) >= 5, found  # the scan actually saw the FAIL returns
    nb = os.path.join(here, "..", "notebooks")
    probe = open(os.path.join(nb, "30_persona_probe.py")).read()
    block = probe[probe.index("# A-09 tests saving a source"):probe.index("\ndef attempt(")]
    assert '"FAIL"' not in block and 'rec.record("A-09", result' in block
    collect = open(os.path.join(nb, "40_collect.py")).read()
    assert not re.search(r"['\"]FAIL['\"]", collect) and "verify_pending(" in collect
