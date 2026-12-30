import ledger_reconcile


def test_a_repeated_end_does_not_lengthen_the_run():
    rows = [
        {"event": "complete", "ts": 90},
        {"event": "start", "ts": 100},
        {"event": "complete", "ts": 110},
        {"event": "complete", "ts": 130},
    ]
    assert ledger_reconcile._latency_s(rows) == 10.0
