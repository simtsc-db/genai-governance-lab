"""Save-time attach evidence and cleanup tests; no live API calls."""
import copy
import json
from types import SimpleNamespace as NS

from genie_attach import (probe_attach, update_attach, delete_fixture, create_service, effective_execute, GENIE)

FIXTURE = {"space_id": "a1b2", "service": "cat.tools.attach_mcp", "pii_groups": ["pii-group", "all-facilities"]}
BASE = {"version": 2, "data_sources": {"tables": [{"identifier": "cat.lab.visits"}]},
        "config": {"instructions": ["preserve me"]}}


class Api:
    def __init__(self, error=None, execute=False):
        self.state = copy.deepcopy(BASE)
        self.error, self.execute = error, execute
        self.etag, self.writes, self.events = 1, [], []
        self.client = NS(api_client=NS(do=self.do))

    def do(self, method, path, **kwargs):
        if "effective-permissions" in path:
            return {"privilege_assignments": [{"privileges": [{"privilege": "EXECUTE"}]}] if self.execute else []}
        if method == "GET":
            return {"serialized_space": json.dumps(self.state), "etag": str(self.etag)}
        body = kwargs["body"]
        assert path == GENIE + "/a1b2" and method == "PATCH"
        assert body["etag"] == str(self.etag), "must use fresh etag, including restore"
        self.writes.append(copy.deepcopy(body))
        if self.error:
            raise ValueError(self.error)
        self.state = json.loads(body["serialized_space"])
        self.etag += 1

    def probe(self, persona):
        return probe_attach(self.client, persona, "persona-app", FIXTURE, lambda *e: self.events.append(e))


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
        assert status == "FAIL" and ev["restore_success"] and api.state == BASE
        if persona == "pii_reader":
            assert observation == "attach not enforced at save time"


def test_attach_effective_execute_skips_before_update():
    api = Api(execute=True)
    assert api.probe("pii_reader")[0] == "SKIP" and not api.writes
    for response in ({}, {"privilege_assignments": [], "next_page_token": "next"}):
        try:
            effective_execute(lambda *a, **k: response, FIXTURE["service"], "app", ["pii-group"])
        except ValueError:
            pass
        else:
            raise AssertionError("incomplete grants must not establish absence")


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
    status, _, ev = api.probe("pii_reader")
    assert status == "FAIL" and ev["restore_success"] and api.state == BASE


def test_outsider_builder_get_refusal_uses_plain_etag_readback():
    for message, change, expected in [
            ("User does not have CAN EDIT on space a1b2", False, "PASS"),
            ("User does not have CAN MANAGE on space a1b2", False, "PASS"),
            ("User does not have CAN EDIT on space a1b2", True, "SKIP"),
            ("403 permission denied", False, "SKIP")]:
        api = Api()
        original = api.do
        def call(method, path, **kwargs):
            if kwargs.get("query", {}).get("include_serialized_space"):
                if change:
                    api.etag += 1
                raise ValueError(message)
            result = original(method, path, **kwargs)
            result.pop("serialized_space", None)
            return result
        api.client.api_client.do = call
        status, _, evidence = api.probe("outsider")
        assert status == expected, (message, evidence)
        assert not api.writes
        assert evidence["refusal_stage"] == "GET serialized_space"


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


def test_attach_accepted_but_stripped_is_skip_for_every_persona():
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
    for held in (False, True):
        calls = []
        def do(method, path, **kwargs):
            calls.append(method)
            return {"privilege_assignments": [{"principal": "clinicians", "privileges": ["EXECUTE"]}] if held else []}
        try:
            delete_fixture(NS(api_client=NS(do=do)), grant, "attach_grant")
        except ValueError as e:
            assert held and "not verified" in str(e)
        else:
            assert not held
        assert calls == ["PATCH", "GET"]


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
