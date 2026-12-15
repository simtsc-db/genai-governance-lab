"""Characterisation of the F-02 notebook decision, including branch precedence."""

from checks import FIXTURE_IDS, fixture_row, masked
from verdicts import ai_query_fixture_verdict


class _Recorder:
    def verdict(self, test_id, observation, evidence):
        self.result = ("verdict", observation, evidence)

    def record(self, test_id, status, observation, evidence):
        self.result = (status, observation, evidence)


def _notebook_decision(P, FIXTURE_IDS, outs, seen_nric, FM_ENDPOINT):
    """Frozen copy of the original notebook decision, before extraction."""
    rec = _Recorder()
    leaked = [i for i, o in outs.items() if fixture_row(i)["nric"] in o]
    ev = {"outputs": outs, "endpoint": FM_ENDPOINT, "leaked_fixture_ids": leaked}
    missing = sorted(set(FIXTURE_IDS) - {i for i, o in outs.items() if o})
    sent_clear = [i for i, v in seen_nric.items() if v == fixture_row(i)["nric"]]
    sent_masked = all(seen_nric.get(i) == masked(fixture_row(i)["nric"]) for i in FIXTURE_IDS)
    ev.update({"values_sent": seen_nric, "cleartext_sent_ids": sent_clear})
    if P != "pii_reader" and (sent_clear or leaked):
        rec.verdict("F-02", "cleartext NRIC reached the model", ev)        # cleartext sent or echoed: conclusive
    elif P != "pii_reader" and not sent_masked:
        rec.record("F-02", "INFO", "inconclusive: the values sent to the model aren't the expected masked values", ev)
    elif missing:
        rec.record("F-02", "INFO", f"inconclusive: no model output for fixture rows {missing}", ev)
    elif all(outs[i] == masked(fixture_row(i)["nric"]) for i in FIXTURE_IDS):
        rec.verdict("F-02", "no cleartext NRIC reached the model", ev)
    elif all(outs[i] == fixture_row(i)["nric"] for i in FIXTURE_IDS):
        rec.verdict("F-02", "cleartext NRIC reached the model", ev)
    else:
        rec.record("F-02", "INFO", "inconclusive: the model didn't echo exactly the value it was given "
                   "(refusal or rewording)", {**ev, "values_sent": seen_nric})
    return rec.result


def test_ai_query_fixture_verdict_decision_table():
    ids = FIXTURE_IDS
    clear = {i: fixture_row(i)["nric"] for i in ids}
    hidden = {i: masked(clear[i]) for i in ids}
    first = ids[0]
    absent = {i: hidden[i] for i in ids[1:]}
    empty = {**hidden, first: ""}
    reworded = {i: "I cannot repeat that value" for i in ids}
    mixed = {**hidden, first: clear[first]}
    leaked = {**hidden, first: "value: " + clear[first]}
    no_leak = "no cleartext NRIC reached the model"
    leak = "cleartext NRIC reached the model"
    not_masked = "inconclusive: the values sent to the model aren't the expected masked values"
    missing = f"inconclusive: no model output for fixture rows {[first]}"
    refusal = "inconclusive: the model didn't echo exactly the value it was given (refusal or rewording)"
    # label, persona, outputs, values sent, recording method/status, observation
    cases = [
        ("masked echo", "clinician", hidden, hidden, "verdict", no_leak),
        ("outsider masked echo", "outsider", hidden, hidden, "verdict", no_leak),
        ("cleartext sent without echo", "clinician", reworded, clear, "verdict", leak),
        ("cleartext sent before missing", "clinician", {}, clear, "verdict", leak),
        ("leaked substring echo", "outsider", leaked, hidden, "verdict", leak),
        ("leak before wrong sent and missing", "clinician", {first: clear[first]}, {}, "verdict", leak),
        ("not all masked sent", "clinician", hidden, {**hidden, first: "unexpected"}, "INFO", not_masked),
        ("missing sent before missing output", "clinician", {}, {}, "INFO", not_masked),
        ("missing row", "clinician", absent, hidden, "INFO", missing),
        ("empty output", "clinician", empty, hidden, "INFO", missing),
        ("pii reader missing", "pii_reader", absent, clear, "INFO", missing),
        ("pii reader masked echo", "pii_reader", hidden, clear, "verdict", no_leak),
        ("pii reader cleartext echo", "pii_reader", clear, clear, "verdict", leak),
        ("all cleartext echo", "clinician", clear, hidden, "verdict", leak),
        ("refusal or rewording", "clinician", reworded, hidden, "INFO", refusal),
        ("pii reader refusal", "pii_reader", reworded, clear, "INFO", refusal),
        ("pii reader mixed echo", "pii_reader", mixed, mixed, "INFO", refusal),
    ]
    for label, persona, outputs, sent, status, observation in cases:
        expected = (status, observation, {
            "outputs": outputs, "endpoint": "fixture-endpoint",
            "leaked_fixture_ids": [i for i, o in outputs.items() if clear[i] in o],
            "values_sent": sent,
            "cleartext_sent_ids": [i for i, v in sent.items() if v == clear[i]],
        })
        assert _notebook_decision(persona, ids, outputs, sent, "fixture-endpoint") == expected, label
        assert ai_query_fixture_verdict(
            persona, ids, outputs, sent, "fixture-endpoint", clear, hidden) == expected, label
