"""Owner decisions of 2026-11-28: role-redirect's wiring, role-decomposer and role-prompt are retired.

Retired means switched off and marked retired, not deleted: the role code, the watch sweep and every
past record stay. Restore is NOT a full revert (it would drop the revival re-seed this change adds):
delete the row's DECLARED_RETIREMENTS entry, re-arm its switch, then run an evidenced transition
(ARCHITECTURE.md, RedirectAgent note). Each test below pins
one switched-off path, and fails if that path is switched back on.

- role-decomposer: the dispatch seam no longer selects it (it matched 0 of 2,003 dispatches and wrote
  ~30 no-op `not_epic` selector events a day), and a redirect `decompose` verdict no longer calls it.
- role-redirect: the tick's watch sweep no longer calls the role or writes corpus rows
  (ORCH_REDIRECT_SWEEP_RECORD_CORPUS defaults to 0), and the apply step is disarmed
  (ORCH_REDIRECT_APPLY_BOOTSTRAP defaults to 0). The watch sweep itself still runs every tick.
- role-prompt: retired by its pre-committed replay test (8/31 first-try fleet-validator passes on
  the hard cases against a bar of 22/31). The dispatch seam now selects no role at all, and the
  advisor never offers it.
- All four ledger rows read `retired` by decision, so the value-chain monitor drops them, an
  expiry-retired row cannot be revived on a timer, and the weekly review does not ask to re-arm.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import capabilities
import feedback
import redirect_apply
import redirect_plan
import roles
import switch_review
import value_chain_monitor as monitor

ROOT = Path(__file__).resolve().parent.parent
ORCHESTRATE = ROOT / "orchestrate.sh"
RETIRED = ("role-redirect", "redirect-apply-bootstrap", "role-decomposer", "role-prompt")
NOW = 1_800_000_000

EPIC = {
    "target": "owner/repo#7",
    "task_type": "epic",
    "lane": "epic_lane",
    "goal": "Deliver the epic",
    "prompt": "short prompt",
}


def _tick_default(flag: str) -> str:
    """The value the tick exports for `flag` when nothing sets it, by running its export line."""
    lines = [
        line
        for line in ORCHESTRATE.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"export {flag}=")
    ]
    assert len(lines) == 1, (flag, lines)
    out = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", f'unset {flag}; {lines[0]}; printf %s "${flag}"'],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout


def test_dispatch_seam_selects_records_and_routes_no_retired_role(monkeypatch):
    """An underspecified epic matched both dispatch-seam roles once: it now writes no selector event,
    reads no capacity and runs neither role."""
    roles.reset_role_invocation_counts()
    events: list[tuple] = []
    monkeypatch.setattr(
        feedback, "record_role_selector_event", lambda *a, **kw: events.append((a, kw))
    )

    def refuse(*_a, **_kw):
        raise AssertionError("a retired dispatch-seam role or its routing ran")

    monkeypatch.setattr(roles, "route_role", refuse)
    monkeypatch.setattr(roles.router, "load_capacity", refuse)
    monkeypatch.setattr(roles, "run_decomposer_agent", refuse)
    monkeypatch.setattr(roles, "run_prompt_agent", refuse)
    out = roles.activate_dispatch_roles(EPIC, "BASE", cwd=".", env={"ORCH_ROLE_SHADOW": "1"})
    assert roles.DISPATCH_ROLES == ()
    assert out == {
        "prompt": "BASE",
        "accepted_role_run_ids": [],
        "rejected_role_run_ids": [],
        "selectors": [],
        "results": [],
    }
    assert events == []
    roles.reset_role_invocation_counts()

    architecture = ROOT / "ARCHITECTURE.md"
    archive = ROOT / "docs" / "archive" / "2026-12-24-architecture-history.md"
    if (ROOT / "src").is_dir() or architecture.is_file():
        assert "docs/archive/2026-12-24-architecture-history.md" in architecture.read_text(
            encoding="utf-8"
        )
        text = archive.read_text(encoding="utf-8")
        for role in ("PromptAgent", "DecomposerAgent"):
            callout = re.search(
                rf"^## {role}\b[^\n]*\n\n(> \*\*Retired [^\n]*\n(?:>[^\n]*\n)*)", text, re.M
            )
            assert callout, f"Missing {role} retirement callout in {archive.name}"
            callout_text = " ".join(line[1:].strip() for line in callout[1].splitlines())
            status = callout_text.partition("Restore:")[0]
            message = f"{role} retirement callout must describe an empty DISPATCH_ROLES registry"
            assert re.search(r"Off: `roles\.DISPATCH_ROLES` is (?:now )?empty\b", status), message


def test_a_decompose_verdict_keeps_the_deterministic_brief_and_never_calls_the_role(
    monkeypatch,
):
    roles.reset_role_invocation_counts()
    monkeypatch.setenv("ORCH_ROLE_SHADOW", "1")
    monkeypatch.setenv("ORCH_CAPABILITY_HEARTBEATS", "0")

    def refuse(*_a, **_kw):
        raise AssertionError("a decompose plan reached the retired decomposer")

    monkeypatch.setattr(roles, "run_decomposer_agent", refuse)
    monkeypatch.setattr(roles.feedback, "record_role_selector_event", refuse)
    rep = redirect_plan.plan(
        {"target": "o/r#1", "policy_decision": {"action": "decompose"}}, next_agent="codex"
    )
    assert rep["dry_run_only"] is True
    assert rep["decomposition"] == {
        "proposal": None,
        "reason": redirect_plan.DECOMPOSER_RETIRED_REASON,
    }
    assert "role-decomposer retired 2026-11-28" in rep["prompt_text"]
    assert "split the work into 2-3" in rep["prompt_text"]


def test_the_tick_keeps_the_watch_sweep_but_calls_no_redirect_role_and_applies_nothing():
    assert _tick_default("ORCH_REDIRECT_SWEEP_RECORD_CORPUS") == "0"
    assert _tick_default("ORCH_REDIRECT_APPLY_BOOTSTRAP") == "0"
    assert redirect_apply.flag_enabled({}) is False
    text = ORCHESTRATE.read_text(encoding="utf-8")
    # The demand instrument stays: the sweep runs every tick and writes redirect-sweep.json; only
    # the role arguments sit behind the (now default-off) recording switch.
    assert re.search(
        r'^redirect_sweep_args=\(--write "\$STAMP_DIR/redirect-sweep\.json"\)$', text, re.M
    )
    assert re.search(
        r'^if \[\[ "\$\{ORCH_REDIRECT_SWEEP_RECORD_CORPUS:-0\}" == "1" \]\]; then\n'
        r"  redirect_sweep_args\+=\(--record-corpus --dispatch-redirect-agent\)",
        text,
        re.M,
    )


def test_the_retired_rows_are_retired_by_decision_and_leave_the_monitor(tmp_path):
    path = tmp_path / "capabilities.json"
    for name in ("role-triage", *RETIRED):
        capabilities.register(name, {"status": "wired"}, path)
    ledger = capabilities.load(path)
    for name in RETIRED:
        assert ledger[name]["status"] == "retired", (name, ledger[name]["status"])
        assert capabilities.expiry_retirement(ledger[name]) is None, name
        assert ledger[name]["event_history"][-1]["evidence_refs"] == [
            capabilities.DECLARED_RETIREMENTS[name]["evidence_ref"]
        ]
    assert ledger["role-triage"]["status"] != "retired"
    for include_expired in (False, True):
        rows = monitor.report(
            now=NOW, path=path, env={}, inputs={}, include_expired=include_expired
        )["rows"]
        named = {row["capability"] for row in rows}
        assert "role-triage" in named, named
        assert not named & set(RETIRED), named
    for name in ("role-redirect", "role-decomposer", "role-prompt"):
        assert name not in monitor.INPUT_FLAGS
        assert name not in monitor.SITUATION_QUERIES


def test_an_expiry_retired_row_becomes_a_decision_nothing_revives(tmp_path):
    """redirect-apply-bootstrap was retired by its expiry on 2026-11-19 before the decision."""
    path = tmp_path / "capabilities.json"
    name = "redirect-apply-bootstrap"
    row = {**capabilities._blank_capability(name), **capabilities.KNOWN_GATES[name]}
    row.update(expiry=1_000, activation_deadline=1_000, next_transition="retired")
    capabilities.save({name: row}, path)
    assert capabilities.sweep(path, now=1_000) == [name]
    lapsed = capabilities.load(path, create=False)[name]
    assert capabilities.expiry_retirement(lapsed) is not None, "fixture: not a timeout"
    decided = capabilities.load(path)[name]
    assert decided["status"] == "retired"
    assert capabilities.expiry_retirement(decided) is None
    before = path.read_bytes()
    capabilities.load(path)
    assert path.read_bytes() == before, "the decision is recorded once, not on every load"


def test_the_weekly_review_does_not_ask_to_rearm_the_retired_apply_switch(tmp_path):
    path = tmp_path / "capabilities.json"
    for name in sorted(set(switch_review.SWITCH_CAPABILITY.values())):
        capabilities.register(name, {"status": "wired"}, path)
    capabilities.load(path)
    rows = switch_review.switch_states(now=NOW, env={}, path=path)
    off = {row["flag"] for row in rows["held_off"]}
    assert "ORCH_REDIRECT_APPLY_BOOTSTRAP" not in off, rows["held_off"]
    # Control: a live switch held off is still raised.
    assert "ORCH_STRATEGY_EXPERIMENT" in off, off


def test_a_decision_retired_gate_row_revives_only_by_a_recorded_transition(tmp_path, monkeypatch):
    """The documented restore sequence, exactly: (1) delete the row's DECLARED_RETIREMENTS entry,
    (3) an evidenced `transition` to observed, which re-seeds the expiry and `next_transition` a
    live gate needs. Step (2), re-arming the switch, is a default flip outside the ledger. Renewal,
    by hand or on a timer, stays refused. A full revert is NOT the sequence: it would also drop the
    re-seed this tests, and the pre-PR transition fails on the missing `next_transition`."""
    path = tmp_path / "capabilities.json"
    name = "redirect-apply-bootstrap"
    row = {**capabilities._blank_capability(name), **capabilities.KNOWN_GATES[name]}
    row.update(expiry=1_000, activation_deadline=1_000, next_transition="retired")
    capabilities.save({name: row}, path)
    capabilities.sweep(path, now=1_000)  # retired by its expiry, as the live row was on 11-19
    capabilities.load(path)  # the declared retirement turns the timeout into a decision
    decided = capabilities.load(path, create=False)[name]
    assert decided["status"] == "retired" and not decided["next_transition"]
    try:
        capabilities.renew(name, reason="still useful", evidence_refs=["pr#1"], path=path)
    except ValueError:
        pass
    else:
        raise AssertionError("a decision-retired row was renewed")
    # Step 1: delete the declaration. The row stays retired until a reviewed transition.
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, name)
    assert capabilities.load(path)[name]["status"] == "retired"
    try:
        capabilities.transition(name, "observed", reason="restore", path=path)
    except ValueError as exc:
        assert "evidence" in str(exc), exc
    else:
        raise AssertionError("a gate row was revived without evidence")
    now = NOW
    capabilities.transition(
        name, "observed", reason="restore", evidence_refs=["pr#revert"], path=path, timestamp=now
    )
    revived = capabilities.load(path, create=False)[name]
    assert revived["status"] == "observed"
    assert revived["next_transition"] == "retired"
    assert revived["expiry"] == now + capabilities.GATED_TTL_DAYS * 86400
    assert revived["event_history"][-1]["reseeded_gate_fields"]["next_transition"] == "retired"
    # The next load lifts the revived row to its declared status, and nothing re-retires it.
    declared = capabilities.KNOWN_GATES[name]["status"]
    assert capabilities.load(path)[name]["status"] == declared
    assert capabilities.load(path)[name]["status"] == declared


def _report_minimum(**extra):
    return {
        "review_days": 14,
        "raise_count": 0,
        "held_off": [],
        "on_but_idle": [],
        "unconditioned": [],
        "mirror_drift": {"status": "ok"},
        **extra,
    }


def test_a_malformed_ledger_takes_the_unreadable_fallback_and_says_so(tmp_path, capsys):
    """A parseable but malformed ledger never stops the weekly review: every OFF switch is still
    raised (retired or not), and the failure is reported beside the rows instead of swallowed."""
    import json

    listed = tmp_path / "list.json"
    listed.write_text("[]", encoding="utf-8")
    null_row = tmp_path / "null-row.json"
    null_row.write_text(
        json.dumps(
            {"schema_version": capabilities.SCHEMA_VERSION, "capabilities": {"role-prompt": None}}
        ),
        encoding="utf-8",
    )
    for path, needle in ((listed, "not a JSON object"), (null_row, "rows are not objects")):
        rows = switch_review.switch_states(now=NOW, env={}, path=path)
        off = {row["flag"] for row in rows["held_off"]}
        assert off == set(switch_review.SWITCH_CAPABILITY), off
        assert rows["ledger_unreadable"].startswith("ValueError:"), rows
        assert needle in rows["ledger_unreadable"], rows
        assert "ledger unreadable" in capsys.readouterr().err
        text = switch_review.format_report(
            _report_minimum(ledger_unreadable=rows["ledger_unreadable"])
        )
        assert "## Ledger unreadable" in text and needle in text, text
    # A readable ledger reports no failure.
    good = tmp_path / "good.json"
    capabilities.register("strategy-experiments", {"status": "wired"}, good)
    assert "ledger_unreadable" not in switch_review.switch_states(now=NOW, env={}, path=good)


def test_reviving_a_decision_retired_gate_with_intact_fields_still_needs_evidence(tmp_path):
    """Evidence is required for every revival of a decided gate retirement, not only when fields
    must be re-seeded. Here the expiry and `next_transition` survived the decision."""
    path = tmp_path / "capabilities.json"
    name = "strategy-experiments"  # a live gate, retired here by a recorded decision
    capabilities.save({}, path)
    capabilities.load(path)
    capabilities.transition(name, "retired", reason="decided", evidence_refs=["d#1"], path=path)
    row = capabilities.load(path, create=False)[name]
    assert row["next_transition"] and row["expiry"] > NOW - 10**9, row
    try:
        capabilities.transition(name, "observed", reason="restore", path=path)
    except ValueError as exc:
        assert "evidence" in str(exc), exc
    else:
        raise AssertionError("a decision-retired gate with intact fields revived without evidence")
    capabilities.transition(name, "observed", reason="restore", evidence_refs=["pr#1"], path=path)
    revived = capabilities.load(path, create=False)[name]
    assert revived["status"] == "observed"
    assert "reseeded_gate_fields" not in revived["event_history"][-1]


def test_a_retirement_fixture_reports_the_decision_only_while_it_is_declared(monkeypatch):
    """Deleting the DECLARED_RETIREMENTS entry (restore step 1) hands each fixture back to the
    capability's live predicate, so a restored capability is checked for recurrence again."""
    import capability_recurrence_check as rc

    fixtures = {f["capability"]: f for f in rc.PREDICATE_FIXTURES}
    calls: list[str] = []

    def heartbeat(cid):
        calls.append(cid)
        return {"fires": True, "detail": {"live": cid}}

    def flag(name, want="1"):
        calls.append(name)
        return {"fires": True, "detail": {"live": name}}

    monkeypatch.setattr(rc, "_predicate_heartbeat", heartbeat)
    monkeypatch.setattr(rc, "_predicate_flag", flag)
    for cid in RETIRED:
        got = fixtures[cid]["check"]()
        assert got["fires"] is False and got["detail"]["retired"], (cid, got)
    assert calls == []
    live = {
        "role-redirect": "ORCH_REDIRECT_SWEEP_RECORD_CORPUS",
        "redirect-apply-bootstrap": "ORCH_REDIRECT_APPLY_BOOTSTRAP",
        "role-decomposer": "ORCH_ROLE_SHADOW",
        "role-prompt": "role-prompt",
    }
    for cid in RETIRED:
        monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, cid)
        got = fixtures[cid]["check"]()
        assert got == {"fires": True, "detail": {"live": live[cid]}}, (cid, got)
    assert calls == [live[cid] for cid in RETIRED]


def test_an_unhashable_status_takes_the_unreadable_fallback(tmp_path):
    import json

    path = tmp_path / "unhashable.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": capabilities.SCHEMA_VERSION,
                "capabilities": {"x": {**capabilities._blank_capability("x"), "status": ["bad"]}},
            }
        ),
        encoding="utf-8",
    )
    rows = switch_review.switch_states(now=NOW, env={}, path=path)
    assert rows["ledger_unreadable"].startswith("TypeError:"), rows
    assert {r["flag"] for r in rows["held_off"]} == set(switch_review.SWITCH_CAPABILITY)


def test_blank_evidence_refs_do_not_count_as_evidence(tmp_path):
    """`--evidence-ref ""` and whitespace-only refs must not satisfy the revival evidence rule,
    in the function or through the CLI that calls it."""
    path = tmp_path / "capabilities.json"
    name = "strategy-experiments"
    capabilities.save({}, path)
    capabilities.load(path)
    capabilities.transition(name, "retired", reason="decided", evidence_refs=["d#1"], path=path)
    for refs in ([""], ["  "], ["", "\t "]):
        try:
            capabilities.transition(name, "observed", reason="r", evidence_refs=refs, path=path)
        except ValueError as exc:
            assert "evidence" in str(exc), exc
        else:
            raise AssertionError(f"blank evidence refs revived the row: {refs!r}")
    cli = subprocess.run(
        [
            sys.executable,
            # The imported module's own file: `src/` in a checkout, flat in the exec mirror.
            str(Path(capabilities.__file__).resolve()),
            "transition",
            "--name",
            name,
            "--to",
            "observed",
            "--reason",
            "r",
            "--evidence-ref",
            "",
            "--evidence-ref",
            "  ",
        ],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "ORCH_LOCAL_RUNTIME": str(tmp_path),
            capabilities.LEDGER_PATH_ENV: str(path),
        },
    )
    assert cli.returncode != 0 and "evidence" in cli.stderr, (cli.returncode, cli.stderr[-400:])
    assert capabilities.load(path, create=False)[name]["status"] == "retired"
    capabilities.transition(name, "observed", reason="r", evidence_refs=[" pr#1 "], path=path)
    assert capabilities.load(path, create=False)[name]["event_history"][-1]["evidence_refs"] == [
        "pr#1"
    ]
