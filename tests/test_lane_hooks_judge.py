"""closer:judge (owner decision 2026-12-08, "Activate, capped"): partitioned-review at the closer's
judge for a PR whose diff is over the judge's 30,000-character cut, at most 10 parts per PR."""

from __future__ import annotations

import json
import shlex
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

import adapters
import agy_fallback
import capability_advisor
import dispatcher
import lane_hooks as lh
import partitioned_review as pr
import router

HOOK = "closer:judge"
CAP = "partitioned-review"


def _section(path: str, lines: int) -> str:
    head = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{lines} @@\n"
    return head + "".join(f"+value_{i} = compute({i})  # {path}\n" for i in range(lines))


def _answer() -> dict:
    return {"experiment_id": "advice:t", "capabilities": [{"capability_id": CAP, "bound": True}]}


def _target(side: str) -> str:
    return next(f"o/r#{n}" for n in range(1, 500) if lh.arm(HOOK, CAP, f"o/r#{n}") == side)


def _decide(diff: str, target: str = "o/r#1", runners: dict | None = None, recorded=None):
    return lh.at_decision(
        HOOK,
        target=target,
        repository="o/r",
        text="t",
        context={"judge_diff": diff, "judge_diff_cut": lh.JUDGE_DIFF_CUT, "title": "T"},
        advise=lambda *a, **k: _answer(),
        recorder=(lambda cid, exp, **kw: recorded.append(kw)) if recorded is not None else None,
        record=recorded is not None,
        state={},
        runners=runners if runners is not None else {},
    )


@pytest.fixture(autouse=True)
def _no_ledger_writes(monkeypatch):
    monkeypatch.delenv("ORCH_PARTITIONED_REVIEW_DISABLED", raising=False)
    monkeypatch.setattr(pr, "_capability_heartbeat", lambda *a, **k: None)


BIG = _section("src/app.py", 1200)  # ~50k characters, over the cut


def test_the_judge_hook_binds_partitioned_review_with_a_preparer_a_runner_and_a_caller():
    assert lh.CLOSER_JUDGE_HOOK == HOOK
    assert lh.bound_hooks()[HOOK] == [CAP]
    assert lh.PREPARERS[CAP] is lh.judge_partition_applies
    assert lh.ARM_RUNNERS[CAP] is lh.judge_partition_review
    assert CAP in lh.LANE_FIT
    assert capability_advisor.CONSULT_SITES[HOOK]["caller"].endswith("closer_core.py")
    # Scored by truth the judge did not write (2026-12-10): the closer's disposition IS the judge's
    # ruling at this hook, so the lane's reader would score a stricter judge as a loss.
    assert lh.HOOK_OUTCOME_READERS[HOOK] is lh.judge_outcome
    rows = {
        r["capability"]: r for r in lh.coverage(ledger={}, hooks=lh.bound_hooks(), own={})["rows"]
    }
    assert rows[CAP]["stops_at"] == "no_arm_yet" and rows[CAP]["hooks"] == [HOOK]


def test_coverage_counts_judge_arms_as_hooked():
    def event(target, side):
        meta = {"lane_hook": HOOK, "arm": side, "target": target}
        return {"timestamp": 1, "metadata": meta}

    ledger = {CAP: {"event_history": [event("o/r#1", "invoke"), event("o/r#2", "hold")]}}
    rows = {
        r["capability"]: r for r in lh.coverage(ledger=ledger, hooks={HOOK: [CAP]}, own={})["rows"]
    }
    assert (rows[CAP]["stops_at"], rows[CAP]["invoke"], rows[CAP]["hold"]) == ("", 1, 1)


def test_coverage_prints_per_arm_judged_counts_from_the_registered_reader(tmp_path, monkeypatch):
    """Mature assignments on both arms; judged counts come from judge_outcome, not the disposition."""
    now = 2_000_000_000.0
    mature = int(now - lh.JUDGE_AFTER_HOURS * 3600 - 100)
    state = tmp_path / "state"
    core = state / "closer-core"
    core.mkdir(parents=True)
    monkeypatch.setattr(lh, "_state_dir", lambda: state)

    outcomes = core / "outcomes.jsonl"
    rows = [
        {"issue": "o/r#1", "disposition": "met", "pr": 101, "ts": mature + 10},
        {"issue": "o/r#2", "disposition": "met", "pr": 102, "ts": mature + 10},
    ]
    outcomes.write_text("".join(json.dumps(r) + "\n" for r in rows))

    db = tmp_path / "brain.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE runs (run_id TEXT, target TEXT, pr_number INTEGER);
        CREATE TABLE outcomes (run_id TEXT, merged INTEGER, durability TEXT, failure_class TEXT);
        """)
    con.execute("INSERT INTO runs VALUES (?,?,?)", ("r0", "o/r#101", 101))
    con.execute("INSERT INTO outcomes VALUES (?,?,?,?)", ("r0", 1, "durable", None))
    con.execute("INSERT INTO runs VALUES (?,?,?)", ("r1", "o/r#102", 102))
    con.execute("INSERT INTO outcomes VALUES (?,?,?,?)", ("r1", 1, "broke_later", None))
    con.commit()
    con.close()
    monkeypatch.setattr("feedback.DB_PATH", db)

    def event(target, side, ts=mature):
        return {"timestamp": ts, "metadata": {"lane_hook": HOOK, "arm": side, "target": target}}

    ledger = {CAP: {"event_history": [event("o/r#1", "invoke"), event("o/r#2", "hold")]}}
    out = lh.coverage(ledger=ledger, hooks={HOOK: [CAP]}, own={}, now=now)
    row = next(r for r in out["rows"] if r["capability"] == CAP)
    assert (row["invoke"], row["hold"], row["invoke_judged"], row["hold_judged"]) == (1, 1, 1, 1)
    text = "\n".join(lh.format_coverage(out))
    assert "invoke judged 1 / hold judged 1" in text
    cmp = lh.compare(HOOK, CAP, ledger=ledger, now=now)
    assert cmp["invoke"]["success"] == 1 and cmp["hold"]["success"] == 0


def test_coverage_surfaces_a_hook_reader_failure_as_unmeasured(monkeypatch):
    def boom():
        raise RuntimeError("boom")

    ledger = {
        CAP: {
            "event_history": [
                {
                    "timestamp": 1,
                    "metadata": {"lane_hook": HOOK, "arm": "invoke", "target": "o/r#1"},
                }
            ]
        }
    }
    monkeypatch.setitem(lh.HOOK_OUTCOME_READERS, HOOK, boom)
    row = next(
        r
        for r in lh.coverage(ledger=ledger, hooks={HOOK: [CAP]}, own={})["rows"]
        if r["capability"] == CAP
    )
    assert row["stops_at"] == "unmeasured"
    assert "invoke_judged" not in row


def test_the_preparer_applies_only_over_the_cut_and_never_when_disabled(monkeypatch):
    cut = lh.JUDGE_DIFF_CUT
    assert lh.judge_partition_applies({"judge_diff": "x" * cut}) is None
    assert lh.judge_partition_applies({}) is None
    assert "cut at 30,000" in lh.judge_partition_applies({"judge_diff": "x" * (cut + 1)})
    monkeypatch.setenv("ORCH_PARTITIONED_REVIEW_DISABLED", "1")
    assert lh.judge_partition_applies({"judge_diff": "x" * (cut + 1)}) is None


def test_an_arm_is_drawn_only_above_the_cut(monkeypatch):
    recorded: list = []
    small = _decide("x" * lh.JUDGE_DIFF_CUT, recorded=recorded)
    assert small["not_applicable"] == [CAP] and not small["invoke"] + small["hold"]
    assert recorded == []  # no arm, no record
    big = _decide(BIG, recorded=recorded)
    assert big["invoke"] + big["hold"] == [CAP] and len(recorded) == 1
    monkeypatch.setenv("ORCH_PARTITIONED_REVIEW_DISABLED", "1")
    off = _decide(BIG, target="o/r#3", recorded=recorded)
    assert off["not_applicable"] == [CAP] and len(recorded) == 1  # kill switch: no arm drawn


def test_the_invoke_arm_runs_the_reading_and_hands_its_text_to_the_judge():
    calls = []

    def runner(ctx):
        calls.append(ctx)
        return {"status": "complete", "text": "NOTES", "partitions": 3}

    got = _decide(BIG, target=_target("invoke"), runners={CAP: runner})
    assert got["append"] == "NOTES" and got["ran"] == {CAP: {"status": "complete", "partitions": 3}}
    assert len(calls[0]["judge_diff"]) == len(BIG) and calls[0]["target"] == _target("invoke")


def test_the_hold_arm_never_runs_the_reading():
    calls = []
    got = _decide(BIG, target=_target("hold"), runners={CAP: lambda ctx: calls.append(ctx)})
    assert got["hold"] == [CAP] and got["append"] == "" and calls == []


@pytest.mark.parametrize(
    "runner",
    [
        lambda ctx: {"status": "failed", "error": "1 of 3 parts failed", "text": None},
        lambda ctx: 1 / 0,
    ],
)
def test_a_failed_reading_adds_nothing_and_is_recorded(runner):
    got = _decide(BIG, target=_target("invoke"), runners={CAP: runner})
    assert got["invoke"] == [CAP]  # intention to treat: the arm stays as drawn
    assert got["append"] == "" and got["run_failed"] == [CAP]
    assert got["ran"][CAP]["status"] == "failed" and got["ran"][CAP]["error"]


# ---- partitioned_review.review_diff: the reading itself ----


def _good(agent, prompt, **kw):
    pid = prompt.split('"partition_id": "', 1)[1].split('"', 1)[0]
    finding = {"path": "src/app.py", "kind": "criterion_met", "criterion": "x", "detail": "adds x"}
    return {"exit": 0, "output": json.dumps({"partition_id": pid, "findings": [finding]})}


def _review(diff: str, offload, select=lambda: {"agent": "gemini"}, **kw):
    return pr.review_diff(
        diff,
        target="o/r#1",
        title="T",
        criteria="- [ ] x",
        offload_fn=offload,
        select_fn=select,
        **kw,
    )


def test_a_complete_reading_returns_notes_for_every_part_with_a_bounded_wall():
    seen = []

    def offload(agent, prompt, **kw):
        seen.append((agent, kw))
        return _good(agent, prompt, **kw)

    started = time.monotonic()
    out = _review(BIG, offload)
    assert out["status"] == "complete" and out["partitions"] == len(seen) >= 2
    assert out["capped"] is False and out["findings"] == len(seen)
    assert "partitioned-review" in out["text"] and "stops at 30,000" in out["text"]
    for agent, kw in seen:
        assert agent == "gemini" and kw["mode"] == "cheap" and kw["max_network_retries"] == 0
        assert kw["timeout"] == pr.DIFF_PARTITION_TIMEOUT and kw["task_type"] == "review"
        assert kw["request_deadline_mono"] - started <= pr.DIFF_WALL_SECONDS + 1


def test_cheap_review_confinement_bounds_every_partition(monkeypatch):
    """Every cheap partition offload must carry root write_boundary kwargs (A1 / #1634).

      Verified on parent c15e44d5: checkout pre-fix ``partitioned_review`` and ``dispatcher``,
    keep this test file; ``write_boundary`` is missing from offload kwargs and pytest fails."""
    seen = []

    def offload(agent, prompt, **kwargs):
        seen.append(kwargs)
        return _good(agent, prompt, **kwargs)

    monkeypatch.setattr(dispatcher, "offload", offload)
    out = _review(BIG, None)

    assert out["status"] == "complete" and out["partitions"] == len(seen) >= 2
    call_agent = "gemini"
    for call in seen:
        assert call["mode"] == "cheap"
        assert call.get("write_boundary") == pr.diff_review_boundary(call_agent)
    workspaces = {Path(call["cwd"]) for call in seen}
    assert len(workspaces) == len(seen)
    assert not any(path.exists() for path in workspaces)


def test_cheap_review_confinement_excludes_seats_without_a_boundary(monkeypatch):
    monkeypatch.setattr(
        adapters,
        "write_boundary_unenforceable",
        lambda agent: None if agent == "cursor" else "unavailable",
    )
    monkeypatch.setattr(router, "load_capacity", lambda: {})
    only_seen = []

    def select(_task, _capacity, *, only):
        only_seen.append(only)
        return {"agent": "cursor"}

    monkeypatch.setattr(router, "select_agent", select)
    assert pr.select_reviewer() == {"agent": "cursor"}
    assert only_seen == [{"cursor"}]

    monkeypatch.setattr(adapters, "write_boundary_unenforceable", lambda _agent: "unavailable")
    calls = []
    out = _review(BIG, lambda *args, **kwargs: calls.append(args), select=pr.select_reviewer)
    assert out["status"] == "failed" and out["text"] is None and calls == []
    assert only_seen == [{"cursor"}]


@pytest.fixture
def isolated_offload(tmp_path, monkeypatch):
    monkeypatch.delenv("ORCH_OFFLOAD_DISABLED", raising=False)
    monkeypatch.setenv("ORCH_MODEL_PROBE", "0")
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(dispatcher, "shed_hold", lambda _agent: None)
    monkeypatch.setattr(dispatcher, "_capability_heartbeat", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(dispatcher, "_is_git_worktree", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(dispatcher, "_path_prefix", lambda: ":")
    monkeypatch.setattr(dispatcher, "_net_hygiene_prelude", lambda: "")
    monkeypatch.setattr(dispatcher, "_auth_prelude", lambda _agent: "")
    monkeypatch.setattr(dispatcher, "_agent_runtime_prelude", lambda _agent: "")
    monkeypatch.setattr(adapters, "record_ledger", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(adapters, "can_report_cli_identity", lambda _agent: (False, "test"))
    monkeypatch.setattr(dispatcher.feedback, "record_run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(dispatcher.feedback, "record_cost", lambda *_args, **_kwargs: None)


def test_cheap_review_confinement_uses_codex_read_only(monkeypatch, isolated_offload):
    launches = []
    profiles = dispatcher.execution_profiles
    cheap_profile = profiles.get_profile(profiles.default_codex_profile("offload", "cheap"))
    assert cheap_profile["permission_mode"] == "workspace-write"

    def complete_review(cmd, **_kwargs):
        assert cmd[:2] == ["bash", "-lc"]
        argv = shlex.split(cmd[2].removeprefix(":; "))
        launches.append(argv)
        notes = _good("codex", argv[-1])["output"]
        event = {"type": "item.completed", "item": {"type": "agent_message", "text": notes}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(event), "")

    monkeypatch.setenv("ORCH_CODEX_BYPASS_INNER_SANDBOX", "0")
    monkeypatch.setattr(adapters, "profile_codex_binary", lambda model=None: "codex")
    monkeypatch.setattr(dispatcher, "_select_offload_profile", lambda *_args: cheap_profile)
    monkeypatch.setattr(dispatcher.subprocess, "run", complete_review)

    out = _review(BIG, None, select=lambda: {"agent": "codex"}, max_partitions=1)

    (argv,) = launches
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--model") + 1] == cheap_profile["requested_model"]
    assert "--json" in argv
    assert "--add-dir" not in argv
    assert "WRITE BOUNDARY: the filesystem is read-only. Do not create or edit files." in argv[-1]
    assert "If you edit files" not in argv[-1]
    assert out["status"] == "complete" and out["findings"] == 1, out
    assert "src/app.py [criterion_met] (x): adds x" in out["text"]

    # A seat can lose its sandbox after selection. Refuse before launch.
    monkeypatch.setenv("ORCH_CODEX_BYPASS_INNER_SANDBOX", "1")
    refused = _review(BIG, None, select=lambda: {"agent": "codex"}, max_partitions=1)

    assert refused["status"] == "failed" and refused["text"] is None
    assert "inner sandbox is bypassed" in refused["failed"][0]
    assert len(launches) == 1


@pytest.mark.parametrize(("agent", "binary"), [("cursor", "cursor-agent"), ("gemini", "agy")])
def test_cheap_review_confinement_wraps_reviewer_with_seatbelt(
    tmp_path, monkeypatch, isolated_offload, agent, binary
):
    sandbox_exec = tmp_path / "sandbox-exec"
    sandbox_exec.touch()
    monkeypatch.setattr(adapters, "SANDBOX_EXEC", str(sandbox_exec))
    monkeypatch.delenv("CODEX_SANDBOX", raising=False)
    monkeypatch.setattr(agy_fallback, "select", lambda: None)
    monkeypatch.setattr(pr, "CURSOR_VERSIONS", tmp_path / "no-cursor-versions")

    def select_profile(agent, _mode):
        if agent == "gemini":
            return dispatcher.execution_profiles.get_profile("gemini-4-hydrogen-low")
        return None

    monkeypatch.setattr(dispatcher, "_select_offload_profile", select_profile)

    launches = []

    def run_reviewer(cmd, *, cwd, **_kwargs):
        assert cmd[:2] == ["bash", "-lc"]
        argv = shlex.split(cmd[2].removeprefix(":; "))
        workspace = Path(cwd).resolve()
        launches.append((argv, workspace))
        if workspace.name == "part-1":
            prompt_flag = "--print" if agent == "gemini" else "-p"
            reviewer_argv = argv[3:]
            notes = _good(agent, reviewer_argv[reviewer_argv.index(prompt_flag) + 1])["output"]
            return subprocess.CompletedProcess(cmd, 0, notes, "")
        return subprocess.CompletedProcess(
            cmd, 1, "", "sandbox-exec: sandbox_apply: Operation not permitted"
        )

    monkeypatch.setattr(dispatcher.subprocess, "run", run_reviewer)

    out = _review(BIG, None, select=lambda: {"agent": agent}, max_partitions=2)

    assert out["status"] == "failed" and out["text"] is None
    assert out["error"] == "1 of 2 parts failed", out
    (failure,) = out["failed"]
    assert "agent exited 1" in failure
    assert len(launches) == 2
    for argv, workspace in launches:
        assert argv[:2] == [str(sandbox_exec), "-p"] and argv[3] == binary
        profile = argv[2]
        boundary = pr.diff_review_boundary(agent)
        for root in boundary["protect"]:
            assert f'(deny file-write* (subpath "{str(Path(root).resolve())}"))' in profile
        # the part's own cwd, then only what the boundary grants (cursor: launcher scratch dirs)
        assert profile.count("(allow file-write*") == 1 + len(boundary["allow"])
        assert f'(allow file-write* (subpath "{workspace}"))' in profile
        if agent == "gemini":
            assert argv.count("--add-dir") == 1
            assert Path(argv[argv.index("--add-dir") + 1]).resolve() == workspace
        else:  # cursor-agent joins each granted root to its workspace; nothing else
            added = [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"]
            assert added == boundary["allow"]
    assert {workspace.name for _, workspace in launches} == {"part-1", "part-2"}

    # Lose Seatbelt after the dispatcher's initial check but before it wraps the command.
    build_command = adapters.build_command

    def build_then_lose_sandbox(*args, **kwargs):
        command = build_command(*args, **kwargs)
        sandbox_exec.unlink()
        return command

    with monkeypatch.context() as late_failure:
        late_failure.setattr(adapters, "build_command", build_then_lose_sandbox)
        refused = _review(BIG, None, select=lambda: {"agent": agent}, max_partitions=1)

    assert refused["status"] == "failed" and refused["text"] is None
    # The refusal itself, not the path: partitioned_review cuts a reason at 200 characters, and
    # under xdist the tmp path (popen-gwN/...) pushed "is absent" past the cut (2026-12-11).
    assert f"refusing {agent}: a write boundary was requested and " in refused["failed"][0]
    assert len(launches) == 2

    def unexpected_command(*_args, **_kwargs):
        pytest.fail("the dispatcher tried to build a reviewer command without Seatbelt")

    monkeypatch.setattr(adapters, "build_command", unexpected_command)
    refused = _review(BIG, None, select=lambda: {"agent": agent}, max_partitions=1)

    assert refused["status"] == "failed" and refused["text"] is None
    # The refusal itself, not the path: partitioned_review cuts a reason at 200 characters, and
    # under xdist the tmp path (popen-gwN/...) pushed "is absent" past the cut (2026-12-11).
    assert f"refusing {agent}: a write boundary was requested and " in refused["failed"][0]
    assert len(launches) == 2


def test_the_reading_is_capped_at_ten_parts_product_code_first():
    diff = (
        _section("package-lock.json", 3000)
        + _section("tests/test_app.py", 3000)
        + "".join(_section(f"src/m{i}.py", 600) for i in range(12))
    )
    seen = []

    def offload(agent, prompt, **kw):
        seen.append(prompt)
        return _good(agent, prompt, **kw)

    out = _review(diff, offload)
    assert out["status"] == "complete"
    assert len(seen) == out["partitions"] == pr.DIFF_MAX_PARTITIONS < out["total_partitions"]
    assert out["capped"] is True and out["dropped_files"] >= 2
    planned = pr.plan_diff_review(diff, target="o/r#1")
    assert {"package-lock.json", "tests/test_app.py"} <= set(planned["dropped_paths"])
    # Parts are read on a thread pool, so `seen` is in finishing order: pick part 1 by its label.
    first = [p for p in seen if "You are reading part 1 of " in p]
    assert len(first) == 1 and "src/m0.py" in first[0] and "NOT read in full" in out["text"]
    assert all("package-lock.json" not in p for p in seen)


def test_one_failed_part_fails_the_whole_reading_and_returns_no_text():
    def offload(agent, prompt, **kw):
        if "part 2 of" in prompt:
            return {"exit": 124, "output": "", "error": "timed out"}
        return _good(agent, prompt, **kw)

    out = _review(BIG, offload)
    assert out["status"] == "failed" and out["text"] is None and "parts failed" in out["error"]


def test_an_answer_outside_the_shape_fails_the_reading():
    out = _review(BIG, lambda agent, prompt, **kw: {"exit": 0, "output": "looks fine to me"})
    assert out["status"] == "failed" and out["text"] is None


def test_no_reviewer_or_the_kill_switch_means_no_offload(monkeypatch):
    calls = []
    out = _review(BIG, lambda *a, **k: calls.append(a), select=lambda: None)
    assert out["status"] == "failed" and "capacity" in out["error"] and calls == []
    monkeypatch.setenv("ORCH_PARTITIONED_REVIEW_DISABLED", "1")
    assert _review(BIG, lambda *a, **k: calls.append(a))["status"] == "disabled" and calls == []


def test_every_planned_part_fits_the_prompt_limit():
    planned = pr.plan_diff_review(BIG + _section("src/b.py", 900), target="o/r#1", criteria="x")
    for n, part in enumerate(planned["kept"], 1):
        prompt = pr.build_diff_review_prompt(planned["plan"], part, index=n, total=9, cut=30_000)
        assert len(prompt) <= pr.DEFAULT_MAX_PROMPT_CHARS


def test_the_diff_reader_boundary_protects_home_and_grants_only_cursors_own_runtime(
    tmp_path, monkeypatch
):
    """2026-12-10: under {"protect": ["/"]} cursor-agent could not start (17 of 19 readings failed).
    The boundary protects home and the install trees; for cursor it grants only its own agent runtime
    (where the dispatcher already puts its mutable data) and the per-version pid lock, never a
    version's binaries or the real ~/.cursor."""
    monkeypatch.setattr(adapters, "AGENT_RUNTIME", tmp_path / "rt")
    versions = tmp_path / "versions"
    (versions / "2026.12.10-x").mkdir(parents=True)
    monkeypatch.setattr(pr, "CURSOR_VERSIONS", versions)
    home = str(Path("~").expanduser())
    got = pr.diff_review_boundary("cursor")
    assert home in got["protect"] and "/" not in got["protect"]
    assert not any(a == home or home.startswith(a + "/") for a in got["allow"])
    cursor = got["allow"]
    assert cursor == [
        str(tmp_path / "rt" / "cursor"),
        str(versions / "2026.12.10-x" / ".running"),
    ]
    assert str(Path("~/.cursor").expanduser()) not in cursor
    assert (versions / "2026.12.10-x" / ".running").is_dir()
    for agent in ("gemini", "codex"):  # unchanged: the root boundary
        assert pr.diff_review_boundary(agent) == {"protect": ["/"], "allow": []}


def test_a_brace_free_prefix_before_one_object_is_dropped_and_nothing_else_is():
    part = {"partition_id": "p001-diff"}
    obj = json.dumps({"partition_id": "p001-diff", "findings": [], "summary": "s"}, indent=2)
    narration = (
        "Checking the workspace for surrounding test context to interpret the asserts.\n\n\n"
    )
    for prefix in ("\u5929\n", narration):  # both measured from cursor's composer-2.5
        ok, errors = pr.parse_diff_review(prefix + obj, part)
        assert ok == {"findings": [], "summary": "s"} and errors == []
    too_long = "x" * (pr.DIFF_STRAY_PREFIX_CHARS + 1)
    for bad in (too_long + obj, "note: " + obj + " trailing", "} " + obj, "\u5929 not json"):
        got, errors = pr.parse_diff_review(bad, part)
        assert got is None and errors[0].startswith("not one strict JSON object")
