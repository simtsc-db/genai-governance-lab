"""Save-time attach evidence and cleanup tests; no live API calls."""
import copy
import json
from types import SimpleNamespace as NS

from genie_attach import (probe_attach, update_attach, delete_fixture, create_service, effective_execute, GENIE)

FIXTURE = {"space_id": "a1b2", "service": "cat.tools.attach_mcp"}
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
    assert proposed["data_sources"]["mcp_connections"] == [{"connection_name": FIXTURE["service"]}]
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
            effective_execute(lambda *a, **k: response, FIXTURE["service"], "app")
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
    assert status == "FAIL" and not ev["restore_success"] and len(api.writes) == 1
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
