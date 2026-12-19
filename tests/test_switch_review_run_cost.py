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


# --- round 2: the per-repo gh loops and the rg prefilters (2026-12-11) -------------------------


def test_map_in_order_keeps_item_order_and_overlaps_calls():
    import github_api_observer as obs

    spans: dict = {}

    def read(item):
        start = time.monotonic()
        time.sleep(0.2 if item % 2 else 0.05)  # later items can finish first
        spans[item] = (start, time.monotonic())
        return item * 10

    assert obs.map_in_order(read, [1, 2, 3, 4]) == [10, 20, 30, 40]
    assert max(s for s, _ in spans.values()) < min(e for _, e in spans.values()), spans


def test_map_in_order_raises_the_first_failure_in_item_order():
    import github_api_observer as obs

    def read(item):
        if item == 1:
            time.sleep(0.2)
            raise KeyError("first")
        if item == 2:
            raise ValueError("second")
        return item

    try:
        obs.map_in_order(read, [0, 1, 2, 3])
    except KeyError as exc:
        assert "first" in str(exc)
    else:
        raise AssertionError("no exception")
    assert obs.map_in_order(read, [0, 3], workers=1) == [0, 3]


def _slow_rg(tmp_path, *, listing: str, exit_for_fixed: int):
    """An rg that sleeps, records its start and end, and fails only for the fixed-string run."""
    spans = tmp_path / "rg-spans"
    script = tmp_path / "slow-rg"
    script.write_text(
        f"#!{__import__('sys').executable}\n"
        "import sys, time\n"
        "start = time.monotonic(); time.sleep(0.4)\n"
        f"open({str(spans)!r}, 'a').write(f'{{start}} {{time.monotonic()}}\\n')\n"
        f"sys.stdout.write({listing!r})\n"
        f"sys.exit({exit_for_fixed} if '-F' in sys.argv else 0)\n"
    )
    script.chmod(0o755)
    return str(script), spans


def test_the_rg_prefilters_run_together_and_keep_their_own_errors(monkeypatch, tmp_path):
    import credential_redaction as cr

    secret = tmp_path / "gh_cli_token"
    secret.write_text("not-a-real-token-value\n")
    monkeypatch.setenv(cr.SECRET_FILES_ENV, str(secret))
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.log").write_text("nothing\n")
    rg, spans = _slow_rg(tmp_path, listing="", exit_for_fixed=2)
    rep = cr.exposure_report({"r": root}, rg=rg)
    runs = [tuple(map(float, line.split())) for line in spans.read_text().splitlines()]
    assert len(runs) == 2
    assert max(s for s, _ in runs) < min(e for _, e in runs), runs
    assert "gh_cli_token exact-value prefilter: rg exited 2" in rep["unmeasured"]
    assert not any(u.startswith("GitHub-shape prefilter") for u in rep["unmeasured"])
