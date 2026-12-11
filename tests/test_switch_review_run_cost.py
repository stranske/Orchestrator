"""switch_review's weekly run reads each read-only report once and renders its text once (2026-12-11).

Profiled serially, one run took 584 s: the text report was built twice (print, then --text-out),
comparative.report ran three times and capacity.pacing_report three times on one clock, and the
independent read-only sections ran one after another. These tests pin the three repairs by
behaviour, not by source text.
"""

from __future__ import annotations

import json
import time
import types

import switch_review

NOW = 1_800_000_000


def test_a_reused_reader_is_called_once_per_distinct_call_and_restored():
    calls = []
    mod = types.ModuleType("fake_reader")

    def report(db, path, *, now=None):
        calls.append((db, path, now))
        return {"now": now}

    mod.report = report
    memo: dict = {}
    with switch_review._once_per_run(mod, "report", memo):
        assert mod.report is not report
        first = mod.report("db", "hist", now=NOW)
        again = mod.report("db", "hist", now=NOW)
        other = mod.report("db", "hist", now=NOW + 1)  # another clock is another reading
    assert mod.report is report  # restored on exit
    assert first is again and first == {"now": NOW} and other == {"now": NOW + 1}
    assert calls == [("db", "hist", NOW), ("db", "hist", NOW + 1)]
    # The same memo carried into a second block answers from the first block's reading.
    with switch_review._once_per_run(mod, "report", memo):
        assert mod.report("db", "hist", now=NOW) is first
    assert len(calls) == 2


def test_a_reader_that_raises_is_not_memoised_and_is_restored():
    mod = types.ModuleType("fake_reader")
    calls = []

    def report(now=None):
        calls.append(now)
        raise OSError("unreadable")

    mod.report = report
    memo: dict = {}
    with switch_review._once_per_run(mod, "report", memo):
        for _ in range(2):
            try:
                mod.report(NOW)
            except OSError:
                pass
    assert calls == [NOW, NOW] and memo == {} and mod.report is report


def test_read_once_covers_comparative_and_pacing_and_restores_both():
    import capacity
    import comparative

    before = (comparative.report, capacity.pacing_report)
    with switch_review._read_once({}):
        assert comparative.report is not before[0]
        assert capacity.pacing_report is not before[1]
    assert (comparative.report, capacity.pacing_report) == before


def test_write_text_report_writes_the_given_text_without_rendering(tmp_path, monkeypatch):
    def no_render(_rep):
        raise AssertionError("rendered a second time")

    monkeypatch.setattr(switch_review, "format_report", no_render)
    path = tmp_path / "switch-review.md"
    switch_review.write_text_report({}, path, text="already rendered\n")
    assert path.read_text(encoding="utf-8") == "already rendered\n"


def _stub_main(monkeypatch, *, renders: list, slow_s: float = 0.0, spans: list | None = None):
    monkeypatch.setenv("ORCH_VALUE_CHAIN_MONITOR", "0")
    monkeypatch.setenv("ORCH_DISABLE_STEPS", "issue-size-quality")
    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)

    def slow(value):
        def read(**_k):
            start = time.monotonic()
            time.sleep(slow_s)
            if spans is not None:
                spans.append((start, time.monotonic()))
            return value

        return read

    monkeypatch.setattr(switch_review, "credential_exposure", slow({"status": "disabled"}))
    monkeypatch.setattr(switch_review, "fleet_delivery_measures", slow({"status": "disabled"}))
    monkeypatch.setattr(switch_review, "unowned_open_prs", slow({"status": "disabled"}))
    monkeypatch.setenv("ORCH_UNOWNED_PR_SCAN", "1")
    monkeypatch.setattr(
        switch_review, "capability_admission_section", lambda **_k: {"judged": None}
    )
    monkeypatch.setattr(switch_review, "review", lambda **_k: {"generated_at": NOW})
    monkeypatch.setattr(switch_review, "lane_hooks_section", lambda: {"status": "disabled"})

    def render(rep):
        renders.append(sorted(rep))
        return "report\n"

    monkeypatch.setattr(switch_review, "format_report", render)


def test_the_cli_renders_its_text_once_for_print_and_text_out(tmp_path, monkeypatch, capsys):
    renders: list = []
    _stub_main(monkeypatch, renders=renders)
    out = tmp_path / "switch-review.md"
    assert switch_review.main(["--env", "process", "--text-out", str(out)]) == 0
    assert len(renders) == 1
    assert capsys.readouterr().out == "report\n" and out.read_text() == "report\n"
    # The render sees the report after its last additions, not a snapshot taken before them.
    assert "adversarial_shape_measurement_recorded" in renders[0] or (
        "adversarial_shape_measurement_error" in renders[0]
    )


def test_the_tick_shape_renders_once_and_json_alone_renders_nothing(tmp_path, monkeypatch, capsys):
    renders: list = []
    _stub_main(monkeypatch, renders=renders)
    out = tmp_path / "switch-review.md"
    assert switch_review.main(["--json", "--env", "process", "--text-out", str(out)]) == 0
    assert len(renders) == 1 and out.read_text() == "report\n"
    assert json.loads(capsys.readouterr().out)["generated_at"] == NOW
    assert switch_review.main(["--json", "--env", "process"]) == 0
    assert len(renders) == 1


def test_the_independent_sections_overlap(monkeypatch, capsys):
    """The credential scan, the fleet measures and the unowned-PR scan are in flight together:
    every one starts before any one ends. Run one after another, the last would start only after
    the first had ended."""
    renders: list = []
    spans: list = []
    _stub_main(monkeypatch, renders=renders, slow_s=0.3, spans=spans)
    assert switch_review.main(["--json", "--env", "process"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["credential_exposure"] == rep["fleet_delivery_measures"] == {"status": "disabled"}
    assert rep["unowned_open_prs"] == {"status": "disabled"}
    assert len(spans) == 3
    assert max(start for start, _ in spans) < min(end for _, end in spans), spans
