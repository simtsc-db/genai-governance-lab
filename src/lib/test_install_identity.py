"""Tests for the simple install's identities and trust: group identity rules, endpoint ACLs, the catalog owner and
identity store trust, and service principals that wait for an account admin during uninstall.
Split from test_simple_install.py; shared fixture builders live in testsupport_install.py.
Run through: python3 src/lib/test_checks.py (no Databricks needed; tests that need databricks-sdk are reported as
skipped when it isn't installed)."""
import os
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner as R  # noqa: E402
from testsupport_fakes import ROOT, NotFound, make, raises  # noqa: E402
from testsupport_install import REPO, _exc, _preflight_runner  # noqa: E402


def _job_gone(jid):
    raise NotFound(f"job {jid} does not exist")


# ---------------------------------------------------------------------------------------------- review fixes
def test_si_agent_acl_rechecks_the_tag_on_the_live_endpoint():
    from checks import lab_synthetic_tag
    assert lab_synthetic_tag(NS(tags=[NS(key="lab_synthetic", value="true")])) == "true"
    assert lab_synthetic_tag(NS(tags=[NS(key="team", value="x")])) is None and lab_synthetic_tag(NS(tags=None)) is None
    src = open(os.path.join(REPO, "src", "notebooks", "17_genai_setup.py")).read()
    fn = src[src.index("def agent_acl():"):src.index('step("agent_endpoint_id", agent_acl)')]
    assert fn.index("lab_synthetic_tag(ep)") < fn.index("add_acl_entries(")              # checked before any change


def test_si_group_identity_rule():
    v = R.group_identity_verdict
    assert v("g1", "lab_g", [("g1", "lab_g")], ("g1", "lab_g")) is None
    assert "no group ID" in v(None, "lab_g", [("g1", "lab_g")], ("g1", "lab_g"))
    assert "now named" in v("g1", "lab_g", [], ("g1", "other"))                       # renamed
    assert "no longer exists" in v("g1", "lab_g", [("g2", "lab_g")], None)             # replaced
    assert "another group now has its name" in v("g1", "lab_g", [("g2", "lab_g")], None)
    assert "not (only)" in v("g1", "lab_g", [("g1", "lab_g"), ("g2", "lab_g")], ("g1", "lab_g"))
    assert "couldn't read" in v("g1", "lab_g", [], {"error": "HTTP 500"})


def test_si_endpoint_acl_entries_are_tied_to_group_ids():
    setup = open(os.path.join(REPO, "src", "notebooks", "17_genai_setup.py")).read()
    fn = setup[setup.index("def add_acl_entries("):setup.index("# Earlier lab versions recorded ACL entries")]
    assert "groups_named(w, g)" in fn and '"group_id": ids[g]' in fn
    assert fn.index("groups_named(w, g)") < fn.index("patch(add)")                   # resolved before any change
    td = open(os.path.join(REPO, "src", "notebooks", "99_teardown.py")).read()
    loop = td[td.index("acl = {}"):td.index("for (obj_type, obj_id), entries in acl.items():")]
    assert "group_identity_verdict(" in loop and 'get("group_id")' in loop and "not revoked" in loop
    assert td.index("group_identity_verdict(gid") < td.index("remove_acl_entries(t, i, e)")   # checked first


# ---------------------------------------------------------------------------------------------- first seal
def test_si_preflight_stops_the_lab_target_in_a_catalog_others_can_write():
    """Live finding: in a shared catalog 'account users' inherit MODIFY/MANAGE, so anyone could write the lab's manifest
    and identity receipts. Preflight must say so before anything is confirmed or created."""
    eff = {"privilege_assignments": [
        {"principal": "account users", "privileges": [{"privilege": "MODIFY", "inherited_from_type": "CATALOG",
                                                       "inherited_from_name": "cat"}]},
        {"principal": "someone", "privileges": [{"privilege": "ALL_PRIVILEGES"}]}]}

    def api(m, p, query=None, body=None):
        return eff if "effective-permissions/catalog/" in p else {"Resources": []}
    r, w, tables, fs = _preflight_runner("lab")
    w.api_client = NS(do=api)
    rep = r.preflight()
    stop = [d for _, i, d in rep["blockers"] if i == "catalog write access"]
    assert stop and "account users" in stop[0] and "audit target" in stop[0]
    assert not fs.files and not tables.ops                                      # nothing written
    eff["privilege_assignments"] = [{"principal": "someone", "privileges": [{"privilege": "ALL_PRIVILEGES"}]}]
    assert not [1 for _, i, _ in r.preflight()["blockers"] if i == "catalog write access"]
    ra, wa, *_ = _preflight_runner("audit")
    wa.api_client = NS(do=api)
    eff["privilege_assignments"].append({"principal": "account users", "privileges": [{"privilege": "MODIFY"}]})
    assert not [1 for _, i, _ in ra.preflight()["rows"] if i == "catalog write access"]   # audit target: fine


def test_si_uninstall_never_trusts_an_identity_store_others_can_write():
    r, w, tables, fs, calls = make()
    st = r.store(create_generation=True)
    st.open(create=True)
    st.untrusted = True
    assert r.teardown_identities(st, {}) == []                                  # empty store: nothing to delete
    st.add_receipt("service_principal", "clinician", "labtest-clinician", "9", "app",
                   {"confirmed_absent_before": True, "marker": "genie-governance-lab:labtest-clinician"})
    deleted = []
    r.api = lambda m, p, query=None, body=None: deleted.append((m, p)) if m == "DELETE" else {}
    out = r.teardown_identities(st, {})
    assert out and "not deleted" in out[0] and not deleted                      # a receipt others could forge
    # opening for uninstall marks it untrusted instead of failing; normal use still refuses it
    eff = {"privilege_assignments": [{"principal": "account users", "privileges": [{"privilege": "MODIFY"}]}]}
    r.api = lambda m, p, query=None, body=None: eff
    st2 = r.store()
    assert st2.open(create=False, verify_protection=False) and st2.untrusted
    assert isinstance(_exc(lambda: r.store().open(create=False)), R.Unprotected)


def _owner_runner(owner, owner_kind, extra_writers=(), owner_grants=True, fail=None):
    """A lab preflight runner whose catalog is owned by `owner`, with write grants for the caller, the owner (unless
    owner_grants is False) and `extra_writers`. owner_kind: the SCIM kind(s) that have identities named `owner` (a
    str, a list of kinds, or None); fail: a SCIM path whose lookup errors."""
    kinds = [owner_kind] if isinstance(owner_kind, str) else list(owner_kind or [])
    sp_app = "a" * 8 + "-0000-0000-0000-" + "a" * 12
    eff = {"privilege_assignments": [
        {"principal": "someone", "privileges": [{"privilege": "ALL_PRIVILEGES"}, {"privilege": "MANAGE"}]},
    ] + ([{"principal": owner, "privileges": [{"privilege": "ALL_PRIVILEGES"}, {"privilege": "MANAGE"}]}]
         if owner_grants and owner != "someone" else []) + [
        {"principal": "account users", "privileges": [{"privilege": "READ_METADATA", "inherited_from_type": "METASTORE"}]}]
        + [{"principal": x, "privileges": [{"privilege": "MODIFY"}]} for x in extra_writers]}
    scim = {"service_principal": ("ServicePrincipals", "applicationId"), "user": ("Users", "userName"),
            "group": ("Groups", "displayName")}

    def api(m, p, query=None, body=None):
        if "effective-permissions/" in p:
            return eff
        for kind, (path, key) in scim.items():
            if p.endswith("/scim/v2/" + path):
                if fail and fail == path:
                    raise RuntimeError("HTTP 503")
                n = kinds.count(kind)
                return {"Resources": [{key: owner, "id": f"{kind}-{i}"} for i in range(n)]}
        return {"Resources": []}
    r, w, tables, fs = _preflight_runner("lab")
    w.api_client = NS(do=api)
    w.catalogs = NS(get=lambda c: NS(name=c, owner=owner))
    r._trusted = None                                   # resolve the owner for real
    return r, w, tables, fs, sp_app


def test_si_catalog_owned_by_a_service_principal_is_trusted():
    """Live case: a dedicated catalog owned by a provisioning service principal, which also holds ALL PRIVILEGES +
    MANAGE. The owner can always write in its own catalog, so it is trusted; nobody else is."""
    app = "a" * 8 + "-0000-0000-0000-" + "a" * 12
    r, w, tables, fs, _ = _owner_runner(app, "service_principal")
    assert r.trusted_writers() == {"someone", app}
    assert not [1 for _, i, _ in r.preflight()["blockers"] if i == "catalog write access"]
    # anyone else with write access is still refused
    r2, *_ = _owner_runner(app, "service_principal", extra_writers=["account users"])
    stop = [d for _, i, d in r2.preflight()["blockers"] if i == "catalog write access"]
    assert stop and "account users" in stop[0] and app not in stop[0]
    # a user owner is trusted the same way
    r3, *_ = _owner_runner("owner@example.invalid", "user")
    assert "owner@example.invalid" in r3.trusted_writers()


def test_si_catalog_owned_by_a_group_or_unknown_is_not_trusted():
    r, w, tables, fs, _ = _owner_runner("lab_owners", "group")
    assert r.trusted_writers() == {"someone"}
    stop = [d for _, i, d in r.preflight()["blockers"] if i == "catalog write access"]
    assert stop and "lab_owners" in stop[0] and "a group" in stop[0]
    # an owner that doesn't resolve to exactly one identity, or isn't a valid name, is not trusted
    app = "b" * 8 + "-0000-0000-0000-" + "b" * 12
    r2, *_ = _owner_runner(app, None)
    assert r2.trusted_writers() == {"someone"}
    assert R.resolve_owner(NS(api_client=NS(do=lambda *a, **k: {"Resources": [{}]})), 'x" or "1')[0] is None


def _write_stop(r):
    return [d for _, i, d in r.preflight()["blockers"] if i == "catalog write access"]


def test_si_catalog_owner_must_resolve_unambiguously_independent_of_grants():
    """Review item 1: the owner's type is never inferred from its spelling, and a group is refused even when no
    explicit write grant shows up for it."""
    app = "a" * 8 + "-0000-0000-0000-" + "a" * 12
    # a group owner with no explicit grants at all: still refused (it can write as the owner)
    r, *_ = _owner_runner("lab_owners", "group", owner_grants=False)
    stop = _write_stop(r)
    assert stop and "its owner isn't trusted" in stop[0] and "a group" in stop[0]
    # a name a user AND a group share: ambiguous, refused (an e-mail-like name is not proof of a user)
    r, *_ = _owner_runner("owner@example.invalid", ["user", "group"], owner_grants=False)
    assert "a group" in _write_stop(r)[0] and "owner@example.invalid" not in r.trusted_writers()
    # a UUID-shaped name that is also a group's displayName: refused
    r, *_ = _owner_runner(app, ["service_principal", "group"])
    assert _write_stop(r) and app not in r.trusted_writers()
    # two users, or a user and a service principal, with the name: ambiguous
    for kinds in (["user", "user"], ["user", "service_principal"]):
        r, *_ = _owner_runner("owner@example.invalid", kinds, owner_grants=False)
        assert "doesn't resolve to exactly one" in _write_stop(r)[0], kinds
    # nothing resolves, or a lookup fails: refused
    r, *_ = _owner_runner("owner@example.invalid", None, owner_grants=False)
    assert "doesn't resolve to exactly one" in _write_stop(r)[0]
    r, *_ = _owner_runner(app, "service_principal", fail="Groups")
    assert "can't be resolved" in _write_stop(r)[0] and app not in r.trusted_writers()
    # accepted: a single service principal owner, and the deployer as owner (with or without explicit grants)
    r, *_ = _owner_runner(app, "service_principal")
    assert not _write_stop(r) and r.trusted_writers() == {"someone", app}
    r, *_ = _owner_runner("someone", "user")
    assert not _write_stop(r) and r.owner_refusal() is None
    # the identity store applies the same owner rule (a group owner without grants makes it untrusted)
    r, w, *_ = _owner_runner("lab_owners", "group", owner_grants=False)
    w.tables = NS(get=lambda full: NS(owner="someone", table_id="t"))
    assert "catalog owner" in raises(lambda: r.store(r._dep).check_protected(), R.Unprotected)


def test_si_identity_store_trusts_the_same_single_identity_owner():
    app = "a" * 8 + "-0000-0000-0000-" + "a" * 12
    r, w, tables, fs, _ = make()
    r._trusted, r._owner_refusal = {"someone", app}, None
    eff = {"privilege_assignments": [{"principal": app, "privileges": [
        {"privilege": "ALL_PRIVILEGES", "inherited_from_type": "CATALOG", "inherited_from_name": "cat"}]}]}
    r.api = lambda m, p, query=None, body=None: eff
    st = r.store(create_generation=True)
    assert st.open(create=True)                                                 # protected: owner only
    eff["privilege_assignments"].append({"principal": "account users", "privileges": [{"privilege": "MODIFY"}]})
    assert isinstance(_exc(lambda: r.store().open(create=False)), R.Unprotected)


def _pending_setup(deny=True):
    """A lab deployment with one receipted service principal and one receipted group; the account refuses deleting
    service principals (deny=True), as a workspace admin sees it in some accounts (seen live)."""
    from testsupport_fakes import PermissionDenied
    r, w, tables, fs, calls = make()
    live = {"501": {"id": "501", "displayName": "labtest-outsider", "applicationId": "app-501"},
            "601": {"id": "601", "displayName": "labtest_outsiders"}}

    def api(method, path, query=None, body=None):
        if path.startswith(R.ACCOUNT_SCIM):
            sid = path.rsplit("/", 1)[1]
            if method == "DELETE":
                if deny and "/ServicePrincipals/" in path:
                    raise PermissionDenied("Either missing permissions to delete app-501 or deleting own account")
                live.pop(sid, None)
                return {}
            if sid not in live:
                raise NotFound("SCIM_404")
            return live[sid]
        return {}
    r.api = api
    ws_sps = {"501": NS(id="501", display_name="labtest-outsider", application_id="app-501")}

    def sp_get(sid):
        if sid not in ws_sps:
            raise NotFound(f"SP {sid}")
        return ws_sps[sid]
    w.service_principals = NS(get=sp_get, delete=lambda sid: ws_sps.pop(sid, None))
    st = r.store(create_generation=True)
    st.open(create=True)
    st.add_receipt("service_principal", "outsider", "labtest-outsider", "501", "app-501",
                   {"confirmed_absent_before": True, "marker": "genie-governance-lab:labtest-outsider"})
    st.add_receipt("group", "outsiders", "labtest_outsiders", "601", "",
                   {"confirmed_absent_before": True, "marker": "genie-governance-lab:labtest_outsiders"})
    exp = "/Workspace/Users/someone/genai_governance_lab_exports/export.csv"
    fs.files[exp] = "a\r\n1\r\n"
    r.export = lambda dep: {"path": exp, "sha256": R.sha256(fs.files[exp])}
    r.run_job = lambda key, params: {"state": "SUCCESS", "run_id": 1, "url": "u"}
    r._notebook_result = lambda res: {"state": res["state"]}
    destroyed = []

    def destroy(kind, rid, cp, st_):
        destroyed.append((kind, rid))
        if kind == "runner_tables" and st_:
            st_.drop()
        if kind == "bundle_folder":
            for p in [p for p in fs.files if p.startswith(ROOT + "/")]:
                del fs.files[p]
    r._destroy = destroy
    return r, w, tables, fs, live, ws_sps, destroyed


def test_si_uninstall_finishes_everything_else_while_service_principals_wait_for_an_account_admin():
    """Live finding: a workspace admin can delete the lab's account groups but not its account service principals.
    Everything else proven is removed; the service principals lose their workspace assignment and wait, recorded."""
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    msg = raises(lambda: r.teardown(apply=True), R.PendingAccountAdmin)
    assert "labtest-outsider" in msg and "account admin" in msg and "app-501" in msg
    assert "601" not in live and "501" in live                                 # group deleted, SP waits
    assert "501" not in ws_sps                                                  # its workspace access is removed
    assert [k for k, _ in destroyed][-1] == "bundle_folder"                     # the rest was removed
    home = [p for p in fs.files if "teardown-checkpoint-" in p]
    cp = R.unseal(fs.files[home[0]], "cp")
    assert not cp["complete"] and cp["phases"]["identities"] == "pending_account_admin"
    assert {x["state"] for x in cp["receipts"] if x["kind"] == "service_principal"} == {"pending_account_admin"}
    # an account admin deletes it; the next uninstall resumes from the home checkpoint and completes
    del live["501"]
    r2, w2, *_ = make(fs=fs, tables=tables)
    r2.api, r2.w.service_principals = r.api, w.service_principals
    r2._dep = None
    r2.w.jobs = NS(list=lambda name=None: [], get=_job_gone)                                    # the deployment is gone
    r2._destroy = lambda *a: (_ for _ in ()).throw(AssertionError("nothing left to destroy"))
    out = r2.teardown(apply=True)
    assert out["phases"]["identities"] == "done"
    cp = R.unseal(fs.files[home[0]], "cp")
    assert cp["complete"] and {x["state"] for x in cp["receipts"]} == {"deleted"}


def test_si_pending_identities_survive_a_folder_failure_after_the_store_was_dropped():
    """Review item 2 (reproduction): identities pending an account admin, the identity store already dropped, then
    the folder cleanup fails. The resume must use the sealed checkpoint's receipts, not stop on the missing tables."""
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    real = r._destroy

    def failing(kind, rid, cp, st_):
        if kind == "bundle_folder":
            raise R.Stop("couldn't delete x (TEMPORARILY_UNAVAILABLE): uninstall again to resume")
        return real(kind, rid, cp, st_)
    r._destroy = failing
    assert "uninstall again to resume" in raises(lambda: r.teardown(apply=True))
    home = [p for p in fs.files if "teardown-checkpoint-" in p]
    cp = R.unseal(fs.files[home[0]], "cp")
    assert "runner_tables:cat.lab_s" in cp["phases"]["destroyed"] and "bundle_folder:" + ROOT not in \
        cp["phases"]["destroyed"] and cp["phases"]["identities"] == "pending_account_admin"
    assert not [t for t in tables.t if "identity_receipts" in t]               # the store tables are gone

    def resumed():
        r2, w2, *_ = make(fs=fs, tables=tables)
        r2.api, r2.w.service_principals = r.api, w.service_principals
        r2._dep = None
        r2.w.jobs = NS(list=lambda name=None: [], get=_job_gone)                                # the deployment's jobs are gone
        r2._destroy = real
        return r2
    # a tampered checkpoint copy is refused (its checksum no longer matches), nothing more is done
    good = fs.files[home[0]]
    fs.files[home[0]] = good.replace("pending_account_admin", "deleted")
    n = len(destroyed)
    assert "checksum" in raises(lambda: resumed().teardown(apply=True))
    assert len(destroyed) == n
    fs.files[home[0]] = good
    # resume 1: the folder cleanup completes; the service principal still waits for an account admin
    msg = raises(lambda: resumed().teardown(apply=True), R.PendingAccountAdmin)
    assert "labtest-outsider" in msg and [k for k, _ in destroyed][-1] == "bundle_folder"
    cp = R.unseal(fs.files[home[0]], "cp")
    assert "bundle_folder:" + ROOT in cp["phases"]["destroyed"] and not cp["complete"]
    assert {x["state"] for x in cp["receipts"] if x["kind"] == "service_principal"} == {"pending_account_admin"}
    # an account admin deletes it: the next resume confirms the 404 and completes
    del live["501"]
    out = resumed().teardown(apply=True)
    cp = R.unseal(fs.files[home[0]], "cp")
    assert out["phases"]["identities"] == "done" and cp["complete"]
    assert {x["state"] for x in cp["receipts"]} == {"deleted"}


def test_si_still_present_service_principal_keeps_the_checkpoint_open():
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    raises(lambda: r.teardown(apply=True), R.PendingAccountAdmin)
    home = [p for p in fs.files if "teardown-checkpoint-" in p]
    r2, w2, *_ = make(fs=fs, tables=tables)
    r2.api, r2.w.service_principals = r.api, w.service_principals
    r2._dep = None
    r2.w.jobs = NS(list=lambda name=None: [], get=_job_gone)
    assert "account admin" in raises(lambda: r2.teardown(apply=True), R.PendingAccountAdmin)    # not yet deleted
    assert not R.unseal(fs.files[home[0]], "cp")["complete"]


def test_si_unresolved_receipts_are_retried_on_the_next_uninstall():
    """Live finding: a receipt an earlier attempt marked unresolved was skipped on the rerun (only 'active' ones were
    processed), so the identity phase would have counted as done and the identity been left untracked."""
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup(deny=False)
    st = r.store()
    st.open(create=False)
    for rec in st.receipts():
        st.set_receipt_state(rec, "unresolved", "delete failed: an earlier attempt")
    r.teardown(apply=True)
    assert "501" not in live and "601" not in live                               # both retried and deleted


def test_si_unassign_refuses_a_workspace_identity_that_no_longer_matches():
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    ws_sps["501"] = NS(id="501", display_name="renamed", application_id="app-501")
    msg = raises(lambda: r.teardown(apply=True))
    assert "no longer matches the receipt" in msg and "501" in ws_sps and not destroyed


def test_si_unassign_tolerates_flapping_reads_but_needs_three_not_founds_in_a_row():
    """Live finding: right after a workspace SCIM delete the service principal is reported found / not found
    alternately for minutes, so the first verification (24 reads) failed."""
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    sp = ws_sps["501"]
    reads = iter([True, False, True, True, False, False, True, False, False, False])   # True = still found
    deletes = []

    def get(sid):
        if next(reads, False):
            return sp
        raise NotFound(sid)
    w.service_principals = NS(get=lambda sid: sp if sid == "501" and not deletes else get(sid),
                              delete=lambda sid: deletes.append(sid))
    rec = {"scim_id": "501", "display_name": "labtest-outsider", "application_id": "app-501"}
    assert r._unassign_service_principal(rec) == "unassigned from this workspace (verified)"
    assert len(deletes) >= 2                                                    # repeated when it reappeared
    # never three in a row within the bound: not verified (fail closed)
    w.service_principals = NS(get=lambda sid: sp, delete=lambda sid: None)
    assert "didn't verifiably go away" in r._unassign_service_principal(rec)


def test_si_resume_after_account_admin_does_not_recreate_the_folder():
    r, w, tables, fs, live, ws_sps, destroyed = _pending_setup()
    raises(lambda: r.teardown(apply=True), R.PendingAccountAdmin)
    del live["501"]
    r2, w2, *_ = make(fs=fs, tables=tables)
    r2.api, r2.w.service_principals = r.api, w.service_principals
    r2._dep = None
    r2.w.jobs = NS(list=lambda name=None: [], get=_job_gone)
    r2.w.workspace = NS(get_status=lambda p: (_ for _ in ()).throw(NotFound(p)))
    r2.teardown(apply=True)
    assert not [p for p in fs.files if p.startswith(ROOT + "/")]                # nothing written under the folder
