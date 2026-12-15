"""Pure decisions for persona probe evidence."""


def ai_query_fixture_verdict(persona, fixture_ids, outputs, values_sent, endpoint,
                             expected_cleartext, expected_masked):
    """Return (recording, observation, evidence) for the F-02 fixture probe.

    ``recording`` is ``"verdict"`` for a conclusive Recorder.verdict call or
    ``"INFO"`` for Recorder.record. Inputs contain the notebook's already stripped
    outputs and exact fixture values, keyed by visit ID. Preserve the probe's
    precedence: non-reader exposure, unexpected inputs, missing outputs, exact
    masked echo, exact cleartext echo, then refusal/rewording. No I/O or mutation.
    """
    leaked = [i for i, o in outputs.items() if expected_cleartext[i] in o]
    ev = {"outputs": outputs, "endpoint": endpoint, "leaked_fixture_ids": leaked}
    missing = sorted(set(fixture_ids) - {i for i, o in outputs.items() if o})
    sent_clear = [i for i, v in values_sent.items() if v == expected_cleartext[i]]
    sent_masked = all(values_sent.get(i) == expected_masked[i] for i in fixture_ids)
    ev.update({"values_sent": values_sent, "cleartext_sent_ids": sent_clear})
    if persona != "pii_reader" and (sent_clear or leaked):
        return "verdict", "cleartext NRIC reached the model", ev        # cleartext sent or echoed: conclusive
    elif persona != "pii_reader" and not sent_masked:
        return "INFO", "inconclusive: the values sent to the model aren't the expected masked values", ev
    elif missing:
        return "INFO", f"inconclusive: no model output for fixture rows {missing}", ev
    elif all(outputs[i] == expected_masked[i] for i in fixture_ids):
        return "verdict", "no cleartext NRIC reached the model", ev
    elif all(outputs[i] == expected_cleartext[i] for i in fixture_ids):
        return "verdict", "cleartext NRIC reached the model", ev
    else:
        return ("INFO", "inconclusive: the model didn't echo exactly the value it was given "
                "(refusal or rewording)", {**ev, "values_sent": values_sent})
