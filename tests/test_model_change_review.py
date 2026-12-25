"""A main-model change is judged on live work, allowing for what other agents saw in the same weeks."""

import json
import sqlite3
import subprocess
import sys

import pytest

import instrument_findings
import model_change_review as m
import renewal_conditions
import switch_review

DAY = 86400
T0 = m.TEST_FROM + 60 * DAY  # the model changes here
NOW = T0 + 60 * DAY


def _runs(agent, model, start, days, n, passes):
    """n rated runs spread over the days, `passes` of them good, good and bad interleaved."""
    out = []
    for i in range(n):
        ok = (i + 1) * passes // n > i * passes // n
        out.append((agent, model, start + int(days * DAY * i / n), "PASS" if ok else "FAIL", None))
    return out


def _db(tmp_path, rows):
    path = tmp_path / "brain.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE runs (run_id TEXT, agent TEXT, model TEXT, ts INTEGER, "
        "task_type TEXT, mode TEXT, experiment_id TEXT)"
    )
    con.execute("CREATE TABLE outcomes (run_id TEXT, adjudicated_verdict TEXT, failure_class TEXT)")
    for i, row in enumerate(rows):
        if len(row) == 5:
            agent, model, ts, verdict, failure = row
            mode, experiment_id, run_id = "local", None, f"r{i}"
        elif len(row) == 7:
            agent, model, ts, verdict, failure, mode, experiment_id = row
            run_id = f"r{i}"
        else:
            agent, model, ts, verdict, failure, mode, experiment_id, run_id = row
        con.execute(
            "INSERT INTO runs VALUES (?,?,?,?,'implement',?,?)",
            (run_id, agent, model, ts, mode, experiment_id),
        )
        if verdict:
            con.execute("INSERT INTO outcomes VALUES (?,?,?)", (run_id, verdict, failure))
    con.commit()
    con.close()
    return path


def _codex(before=256, after=128):
    """codex: 320 runs on the old model, then 160 on the new one, over 40 days a side."""
    return _runs("codex", "codex:old", T0 - 40 * DAY, 40, 320, before) + _runs(
        "codex", "new", T0, 40, 160, after
    )


def _others(before=80, after=80):
    """An agent on one model throughout, 100 runs a side."""
    return _runs("cursor", "same", T0 - 40 * DAY, 40, 100, before) + _runs(
        "cursor", "same", T0, 40, 100, after
    )


def _one(tmp_path, rows, *, now=NOW, state=None):
    rep = m.review(now=now, db=_db(tmp_path, rows), state=state or {})
    (row,) = [r for r in rep["changes"] if r["model"] == "new"]
    return rep, row


def test_a_clear_drop_is_found_and_an_equal_model_is_not(tmp_path):
    rep, row = _one(tmp_path, _codex(after=96) + _others())
    assert row["state"] == "clear_drop" and row["change"] == pytest.approx(-0.2)
    assert row["previous"] == ["old"] and row["since"] == T0  # the adapter's tag is not the model
    assert [f["model"] for f in m.findings(rep)] == ["new"]
    (tmp_path / "b").mkdir()
    rep, row = _one(tmp_path / "b", _codex() + _others())
    assert row["state"] == "no_clear_drop" and m.findings(rep) == []


def test_a_fall_everyone_saw_is_not_the_models(tmp_path):
    _, row = _one(tmp_path, _codex(after=96) + _others(after=60))
    assert row["raw_change"] == pytest.approx(-0.2) and row["others_change"] == pytest.approx(-0.2)
    assert row["state"] == "no_clear_drop"


def test_without_another_unchanged_agent_there_is_no_verdict(tmp_path):
    rep, row = _one(tmp_path, _codex(after=60))
    assert row["state"] == "no_control" and m.findings(rep) == []


def test_unsettled_unrated_and_excluded_runs_are_not_evidence(tmp_path):
    rows = _codex(after=96) + _others()
    early = T0 + 20 * DAY
    _, row = _one(tmp_path, rows, now=early)
    # 80 runs since the change, the last 7 days of them not settled
    assert row["state"] == "waiting" and row["after"][1] == 53
    (tmp_path / "b").mkdir()
    all_excluded = [
        (a, mod, t, v, "transient_infra" if mod == "new" else f) for a, mod, t, v, f in rows
    ]
    rep = m.review(now=NOW, db=_db(tmp_path / "b", all_excluded), state={})
    assert rep["changes"] == []
    (tmp_path / "c").mkdir()
    seen_new = 0
    partial_excluded = []
    for a, mod, t, v, f in rows:
        if mod == "new":
            seen_new += 1
            partial_excluded.append((a, mod, t, v, None if seen_new <= 40 else "transient_infra"))
        else:
            partial_excluded.append((a, mod, t, v, f))
    _, row = _one(tmp_path / "c", partial_excluded)
    assert row["state"] == "waiting" and row["after"][1] == 40


def test_a_short_lived_model_is_topped_up_or_named(tmp_path):
    middle = _runs("codex", "mid", T0 - 5 * DAY, 5, 40, 32)
    old = _runs("codex", "codex:old", T0 - 45 * DAY, 40, 320, 256)
    new = _runs("codex", "new", T0, 40, 160, 128)
    _, row = _one(tmp_path, old + middle + new + _others())
    assert row["before"][1] == m.BEFORE_MIN and row["previous"] == ["mid", "old"]
    (tmp_path / "b").mkdir()
    rep, row = _one(tmp_path / "b", middle + new + _others())
    assert row["state"] == "no_baseline"
    assert "no comparison, 40 of 110 rated runs before it" in "\n".join(
        m.format_lines(rep, now=NOW)
    )
    # `mid` was itself a change, replaced before it could be read.
    (tmp_path / "c").mkdir()
    rep = m.review(now=NOW, db=_db(tmp_path / "c", old + middle + new + _others()), state={})
    assert [r["state"] for r in rep["changes"] if r["model"] == "mid"] == ["replaced_first"]


def test_a_few_runs_on_another_model_are_not_a_change():
    runs = [{"model": "a", "ts": i} for i in range(40)]
    runs[10] = runs[25] = {"model": "b", "ts": 10}
    assert [h["model"] for h in m.main_models(runs)] == ["a"]


def test_read_runs_excludes_experiments_offloads_and_default_tags(tmp_path):
    assert m.model_name("vibe:default") is None
    assert m.model_name("agy:default") is None
    assert m.model_name("claude-code:default") is None
    assert m.model_name(":default") is None
    assert m.model_name("codex:full:default") is None
    assert m.model_name("default") is None
    assert m.model_name("unknown") is None
    assert m.model_name("<synthetic>") is None
    assert m.model_name("cursor:composer-2.5") == "composer-2.5"
    assert m.model_name("agy:gemini-4-argon-high") == "gemini-4-argon-high"

    rows = [
        ("codex", "codex:old", T0 - 20 * DAY, "PASS", None, "local", None),
        ("cursor", "cursor:composer-2.5", T0 - 19 * DAY, "PASS", None, "local", ""),
        ("gemini", "agy:gemini-4-argon-high", T0 - 18 * DAY, "PASS", None, "full", None),
        ("gemini", "agy:gemini-2.5-pro", T0 - 17 * DAY, "PASS", None, "full", "exp-1"),
        ("codex", "codex:offload-only", T0 - 16 * DAY, "PASS", None, " offload ", None),
        (
            "codex",
            "codex:offload-run-id",
            T0 - 15 * DAY - 60,
            "PASS",
            None,
            "local",
            None,
            "offload:codex:1",
        ),
        ("vibe", "vibe:default", T0 - 15 * DAY, "PASS", None, "local", None),
        ("gemini", "agy:default", T0 - 14 * DAY, "PASS", None, "local", None),
        ("claude", "claude-code:default", T0 - 13 * DAY - 60, "PASS", None, "local", None),
        ("codex", ":default", T0 - 13 * DAY - 30, "PASS", None, "local", None),
        ("codex", "codex:full:default", T0 - 13 * DAY, "PASS", None, "local", None),
    ]
    got = m.read_runs(_db(tmp_path, rows), now=NOW)
    assert [(r["agent"], r["model"]) for r in got] == [
        ("codex", "old"),
        ("cursor", "composer-2.5"),
        ("gemini", "gemini-4-argon-high"),
    ]


def test_main_models_ignores_unrated_runs_and_prevents_spurious_switches(tmp_path):
    unrated_then_rated = [
        {"agent": "gemini", "model": "gemini-2.5-pro", "ts": T0 - 30 * DAY + i, "ok": None}
        for i in range(25)
    ] + [
        {"agent": "gemini", "model": "gemini-4-argon-high", "ts": T0 + i, "ok": True}
        for i in range(25)
    ]
    assert [h["model"] for h in m.main_models(unrated_then_rated)] == ["gemini-4-argon-high"]

    few_rated_plus_unrated = (
        [
            {"agent": "cursor", "model": "composer-auto", "ts": T0 - 30 * DAY + i, "ok": True}
            for i in range(6)
        ]
        + [
            {"agent": "cursor", "model": "composer-auto", "ts": T0 - 25 * DAY + i, "ok": None}
            for i in range(20)
        ]
        + [
            {"agent": "cursor", "model": "composer-2.5", "ts": T0 + i, "ok": True}
            for i in range(25)
        ]
    )
    assert [h["model"] for h in m.main_models(few_rated_plus_unrated)] == ["composer-2.5"]

    rows = [
        # 1. Unrated experiment rows must not create gemini-2.5-pro -> gemini-4-argon-high (0/0)
        *(
            ("gemini", "agy:gemini-2.5-pro", T0 - 30 * DAY + i * 3600, None, None, "full", "exp-g")
            for i in range(30)
        ),
        *(
            ("gemini", "agy:gemini-4-argon-high", T0 + i * 3600, "PASS", None, "local", None)
            for i in range(25)
        ),
        # 2. Single-colon :default rows must not create default -> mistral-medium-3.5 (5/5)
        *(
            ("vibe", "vibe:default", T0 - 30 * DAY + i * 3600, "PASS", None, "local", None)
            for i in range(5)
        ),
        *(
            ("vibe", "vibe:default", T0 - 25 * DAY + i * 3600, None, None, "local", None)
            for i in range(25)
        ),
        *(
            ("vibe", "mistral-medium-3.5", T0 + i * 3600, "PASS", None, "local", None)
            for i in range(25)
        ),
        # 3. Experiment/offload/unrated rows must not create composer-auto -> composer-2.5 (6/6)
        *(
            (
                "cursor",
                "cursor:composer-auto",
                T0 - 30 * DAY + i * 3600,
                "PASS",
                None,
                "local",
                None,
            )
            for i in range(6)
        ),
        *(
            (
                "cursor",
                "cursor:composer-auto",
                T0 - 25 * DAY + i * 3600,
                None,
                None,
                "full",
                "exp-c",
            )
            for i in range(15)
        ),
        *(
            (
                "cursor",
                "cursor:composer-auto",
                T0 - 20 * DAY + i * 3600,
                None,
                None,
                "offload",
                None,
            )
            for i in range(10)
        ),
        *(
            ("cursor", "cursor:composer-2.5", T0 + i * 3600, "PASS", None, "local", None)
            for i in range(25)
        ),
    ]
    rep = m.review(now=NOW, db=_db(tmp_path, rows), state={})
    assert rep["changes"] == []
    assert rep["current"] == {
        "cursor": "composer-2.5",
        "gemini": "gemini-4-argon-high",
        "vibe": "mistral-medium-3.5",
    }


def test_experiment_burst_after_test_from_does_not_truncate_after_window_or_fail_test_reading(
    tmp_path,
):
    burst_t = T0 + 10 * DAY  # mid-way through `new`'s 40-day after window (post-TEST_FROM)
    rows = [
        *_codex(after=96),
        *_others(),
        # Experiment burst (>=14 of 20 runs) must not create a fake switch or truncate `new`
        *(
            ("codex", "exp-challenger", burst_t + i * 60, "PASS", None, "full", "exp-burst")
            for i in range(25)
        ),
        # Offload bursts (by mode or run_id) must not create a fake switch
        *(
            ("codex", "offload-challenger", burst_t + DAY + i * 60, "PASS", None, "offload", None)
            for i in range(25)
        ),
        *(
            (
                "codex",
                "offload-id-challenger",
                burst_t + 2 * DAY + i * 60,
                "PASS",
                None,
                "local",
                None,
                f"offload:codex:{i}",
            )
            for i in range(25)
        ),
        # Single-colon :default burst must not create a fake switch
        *(
            ("codex", "codex:default", burst_t + 3 * DAY + i * 60, "PASS", None, "local", None)
            for i in range(25)
        ),
        # Unrated / learning-excluded burst must not create a fake switch
        *(
            (
                "codex",
                "unrated-challenger",
                burst_t + 4 * DAY + i * 60,
                None if i % 2 == 0 else "FAIL",
                None if i % 2 == 0 else "transient_infra",
                "local",
                None,
            )
            for i in range(25)
        ),
    ]
    rep = m.review(now=NOW, db=_db(tmp_path, rows), state={})
    assert len(rep["changes"]) == 1
    row = rep["changes"][0]
    assert row["agent"] == "codex" and row["model"] == "new"
    assert row["after"] == [96, m.AFTER_RUNS]
    assert row["state"] == "clear_drop"
    assert m.test_reading(rep, now=NOW)["state"] == "waiting"


def test_a_verdict_is_read_once(tmp_path):
    first, row = _one(tmp_path, _codex(after=96) + _others())
    (tmp_path / "b").mkdir()
    again, later = _one(tmp_path / "b", _codex() + _others(), now=NOW + DAY, state=first)
    assert later == row and later["state"] == "clear_drop"
    # and it outlives the lookback that found it
    gone = m.review(now=NOW + 400 * DAY, db=_db_empty(tmp_path), state=again)
    assert [r["model"] for r in gone["changes"]] == ["new"]


def _db_empty(tmp_path):
    (tmp_path / "e").mkdir(exist_ok=True)
    return _db(tmp_path / "e", [])


def _write(tmp_path, monkeypatch, rep):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    m._save(rep)


def test_a_drop_is_one_owner_issue_until_it_is_answered(tmp_path, monkeypatch):
    rep, _ = _one(tmp_path, _codex(after=96) + _others())
    _write(tmp_path, monkeypatch, rep)

    def read():
        return instrument_findings.read_findings(
            instrument_findings.MODEL_CHANGE, state_dir=tmp_path, now=NOW
        )

    (finding,) = read()["findings"]
    assert finding["capability_id"] == "codex" and "new" in finding["kind"]
    body = instrument_findings.issue_body(finding, instrument_findings.MODEL_CHANGE, NOW)
    assert "owner's decision" in body and "deliberate break" not in body
    assert instrument_findings.EXTRA_LABELS[instrument_findings.MODEL_CHANGE] == ("needs-human",)
    m.cite("codex", "new", "https://example.test/decision", now=NOW)
    assert read()["findings"] == []
    # The other way out: the agent has moved on.
    assert m.findings({**rep, "current": {"codex": "newer"}}) == []


def test_a_citation_needs_a_verdict_and_a_decision(tmp_path, monkeypatch):
    rep, _ = _one(tmp_path, _codex(after=96) + _others())
    _write(tmp_path, monkeypatch, rep)
    for agent, model, decision in (("codex", "other", "x"), ("codex", "new", " ")):
        with pytest.raises(ValueError):
            m.cite(agent, model, decision)
    assert m.load_state()["citations"] == []


def _row(state, i=0):
    return {"agent": "codex", "model": f"m{i}", "since": m.TEST_FROM + i, "state": state}


@pytest.mark.parametrize(
    ("states", "cite", "now", "want"),
    [
        (["clear_drop", "no_clear_drop", "no_clear_drop"], True, NOW, "pass"),
        (["clear_drop", "no_clear_drop", "no_clear_drop"], False, NOW, "waiting"),
        (["clear_drop", "waiting"], True, NOW, "waiting"),
        (["clear_drop", "replaced_first"], True, NOW, "fail"),
        ([], False, NOW, "waiting"),
        (["clear_drop"], True, 1814400000 + DAY, "fail"),  # 2027-07-02: past the stop
    ],
)
def test_the_capabilitys_own_test(tmp_path, monkeypatch, states, cite, now, want):
    citations = [{"agent": "codex", "model": "m0", "decision": "d", "ts": 1}] if cite else []
    old = {**_row("clear_drop"), "since": m.TEST_FROM - 1}  # before the test: not counted
    rep = {
        "generated_at": now,
        "current": {},
        "changes": [old, *(_row(s, i) for i, s in enumerate(states))],
        "citations": citations,
    }
    assert m.test_reading(rep, now=now)["state"] == want
    _write(tmp_path, monkeypatch, rep)
    got = renewal_conditions.model_changes_read({}, held_since=0, now=now)
    assert got["state"] == want and f"{len(states)} of 3" in got["line"]


def test_the_weekly_report_prints_it_and_never_a_false_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    assert "unmeasured" in switch_review.main_model_lines(now=NOW)[0]
    got = renewal_conditions.model_changes_read({}, held_since=0, now=NOW)
    assert got["state"] == "unmeasured"
    rep, _ = _one(tmp_path, _codex(after=96) + _others())
    m._save(rep)
    text = "\n".join(switch_review.main_model_lines(now=NOW))
    assert "codex to new" in text and "CLEAR DROP, 256/320 before, 96/160 after" in text
    m.state_path().write_text("{")
    assert "unmeasured" in switch_review.main_model_lines(now=NOW)[0]
    with pytest.raises(ValueError):
        m.load_state()  # never overwritten: its verdicts are read only once


def test_the_command_reads_by_default_and_writes_when_told(tmp_path):
    db = _db(tmp_path, _codex(after=96) + _others())
    env = {"ORCH_STATE_DIR": str(tmp_path), "ORCH_FEEDBACK_DB": str(db), "PATH": "/usr/bin:/bin"}
    env["ORCH_LOCAL_RUNTIME"] = str(tmp_path)

    def run(*args):
        done = subprocess.run(
            [sys.executable, m.__file__, *args], env=env, capture_output=True, text=True, timeout=60
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    assert "main-model changes on live work" in run()
    assert not (tmp_path / m.ARTIFACT).exists()
    run("--write")
    assert json.loads((tmp_path / m.ARTIFACT).read_text())["generated_at"] > 0
