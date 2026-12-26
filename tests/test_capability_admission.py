#!/usr/bin/env python3
"""test_capability_admission.py — the admission gate, wired into the suite so it cannot be skipped.

`capability_admission.py` can compute everything it needs on demand, which is exactly why it needs
this file: a module nobody calls is the defect this project keeps re-committing (`watch.py` and
`features.py` each shipped complete, selftested, and uninvoked). The gate has to be a CALLER of
itself before it is entitled to lecture anything else about callers.

Scope is deliberate. Enforcement binds on capabilities registered from 2026-08-21 onward; the 36
pre-gate capabilities are reported as legacy debt on every run and do not fail the suite. A gate
that is red on arrival gets switched off, and then it protects nothing — so the trade is: block the
next mistake, keep the old debt visible.
"""

from __future__ import annotations

import inspect
import io
import json
import pathlib
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import capabilities
import capability_activation_audit as audit
import capability_admission as admission
import env_prereq


def test_new_capabilities_carry_all_required_parts():
    """A capability added since the gate must bring its caller, heartbeat, fixture and outcome path.

    The eight requirements are not a wish list; each one is a defect that actually happened. Adding
    a capability without them is how six subsystems went dormant, how `issue-readiness` shipped with
    no heartbeat, and how `reference-sync-hygiene` accrued 367 events its own gate could not read.
    """
    # Enforcement is scoped to capabilities registered from 2026-08-21, and registration happens
    # on the running instance. A ledger with no pre-gate rows has no enforced population either,
    # so there is nothing for this to be a gate ON. Name that, do not pass on an empty set.
    env_prereq.require(env_prereq.ledger_legacy_rows_absent())
    rep = admission.report()
    failing = rep["enforced_failing"]
    rows = {r["capability_id"]: r for r in rep["rows"]}
    detail = {cid: rows[cid]["missing"] for cid in failing}
    # A row whose MODULE is not in this checkout cannot have its caller, heartbeat or fixture here
    # either, and `['caller_exists','heartbeat','fixture']` on its own reads as "registered with no
    # implementation — retire it". `evidence-acquisition` was exactly that on 2026-08-22 and
    # retiring it would have discarded merged-ready work. Same helper as the two sibling checks, so
    # all three tell one story.
    assert not failing, (
        f"{len(failing)} capability(ies) added since the admission gate are missing required "
        f"parts: {detail}. Declare them in the ledger, or add an expiring WAIVERS entry with a "
        f"reason — never leave it undeclared." + audit.absent_entrypoint_note(failing)
    )


def test_a_new_declaration_carries_every_part_it_can_declare():
    """The same rule where CI can apply it: the test above skips on a bootstrapped ledger, so an
    incomplete new capability merged with nothing red (2026-11-08 to 2026-12-25)."""
    incomplete = admission.incomplete_new_declarations()
    assert not incomplete, (
        f"new capability declarations missing required parts: {incomplete}. Declare them in "
        "capabilities.KNOWN_DECLARATIONS (ADDING_CAPABILITIES.md says how)."
    )


def test_the_new_declaration_check_stops_a_bare_row_and_passes_a_complete_one(monkeypatch):
    bare = {"status": "generated", "entrypoint": "campaign_trial.py", "name": "demo"}
    whole = dict(capabilities.KNOWN_DECLARATIONS["review-outcomes"])
    monkeypatch.setitem(capabilities.KNOWN_DECLARATIONS, "demo-bare", bare)
    monkeypatch.setattr(
        admission,
        "DECLARED_BEFORE_CI_JUDGED",
        admission.DECLARED_BEFORE_CI_JUDGED - {"review-outcomes"},
    )
    assert whole["status"], "review-outcomes is the last capability added before this check"
    got = admission.incomplete_new_declarations()
    assert set(got) == {"demo-bare"}
    assert {"kill_switch", "rollback", "consumer_acts", "findable"} <= set(got["demo-bare"])


def test_dated_promises_left_an_artifact():
    """A cited decision record must exist, and a passed deadline must have produced one.

    This is the 2026-07-15 range-lane failure expressed as a test: the review fired
    (`lastRunAt` 2026-07-15T18:00:04Z), wrote nothing, the flag auto-reverted the next day and
    stayed off 36 days, and `orchestrate.sh:95` cited the record nobody wrote. Nothing in the
    system objected. Now something does.
    """
    com = admission.commitments()
    assert not com["dangling_citations"], (
        "code or docs cite a dated record that does not exist — either write the record or drop "
        f"the citation: {com['dangling_citations']}"
    )
    assert not com["overdue_without_record"], (
        "a deadline passed with no record naming its subject. A bounded trial must end by a "
        f"DECISION, not by timeout: {com['overdue_without_record']}"
    )


def test_every_requirement_can_fail():
    """A predicate that cannot fail is decoration, and decoration is what prose rules turned out to be."""
    ctx = {"audit_rows": {}, "fixtures": set()}
    empty = capabilities._blank_capability("capability:nothing-declared")
    empty["event_history"] = [{"timestamp": admission._now(), "type": "migrated"}]
    for name, fn in admission.REQUIREMENTS:
        try:
            ok, _ = fn(empty, ctx)
        except Exception:  # noqa: BLE001
            ok = False
        assert not ok, f"requirement {name!r} passes a capability that declares nothing"


def test_legacy_debt_is_reported_not_forgiven():
    """Scoping must not become amnesty.

    Legacy capabilities are excluded from FAILING, never from REPORTING. If the exemption were
    pushed into the predicates instead of the row, the debt would read as compliance — which is
    precisely how "all findings resolved; nothing dropped" coexisted with 13 blocked capabilities.
    """
    env_prereq.require(env_prereq.ledger_legacy_rows_absent())
    rep = admission.report()
    legacy = [r for r in rep["rows"] if r["legacy"]]
    assert legacy, "expected pre-gate capabilities to be marked legacy"
    assert any(r["missing"] for r in legacy), "legacy rows must still name what they are missing"
    assert all(not r["enforced"] for r in legacy)
    assert isinstance(rep["legacy_debt"], list)


def test_waivers_are_bounded_not_just_dated():
    """An exception with no end date — or a fake one — is how "temporary" lasted a month at a time.

    A break-test set a waiver expiry to 9999999999 and every check still passed: the waiver had "an
    expiry", so the rule was satisfied while the exemption was permanent in practice. Requiring the
    expiry to be WITHIN a horizon is what makes it a real deadline.
    """
    ledger = capabilities.load_declared(capabilities.REG)
    known = set(ledger) | set(capabilities.declared_row_ids())
    for cap_id in admission.WAIVERS:
        assert cap_id in known, f"WAIVERS names unknown capability {cap_id!r}"
    problems = admission.waiver_problems()
    assert not problems, f"illegitimate waivers: {problems}"


def test_waiver_validation_and_consumer_symbol_resolution_cover_invalid_inputs(monkeypatch):
    """A waiver needs both human rationale and a genuinely bounded expiry.

    Static consumer resolution must also follow a class path rather than accepting
    a same-named symbol elsewhere in the module.
    """
    now = 1_700_000_000
    monkeypatch.setattr(admission, "_now", lambda: now)
    monkeypatch.setattr(
        admission,
        "WAIVERS",
        {
            "no-reason": {"expires": now + 1},
            "no-expiry": {"reason": "temporary"},
            "unbounded": {"reason": "temporary", "expires": now + 91 * 86400},
        },
    )
    assert admission.waiver_problems() == [
        "no-reason: no reason",
        "no-expiry: no expiry",
        "unbounded: expiry is 91d out, beyond the 90d limit — that is a permanent exemption "
        "wearing a deadline",
    ]
    text = """\
class Expected:
    async def consume(self):
        pass

thing: int = 1
"""
    assert admission._python_symbol_defined(text, "Expected.consume")
    assert admission._python_symbol_defined(text, "thing")
    assert not admission._python_symbol_defined(text, "Expected.missing")
    assert not admission._python_symbol_defined("not valid python(", "anything")


def test_admission_context_and_commitments_fail_closed_without_live_state(monkeypatch, tmp_path):
    """Unreadable monitor/audit inputs remain named findings or skipped, never live I/O."""
    import feedback
    import value_chain_monitor as monitor

    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(
        monitor, "acted_on_index", lambda *_args: (_ for _ in ()).throw(OSError("unreadable"))
    )
    admission._ACTED_ON_CACHE.clear()
    context = admission.acted_on_context({"capability-a": {}}, now=1_700_000_000)
    assert context["acted_on"] is None
    assert context["acted_on_reason"].startswith("OSError: unreadable")

    audits = tmp_path / "audits"
    audits.mkdir()
    monkeypatch.setattr(admission, "AUDITS", audits)
    (tmp_path / "good.py").write_text("# see 2026-01-02-thing-PLAN.md\n")
    (tmp_path / "bad.py").write_text(
        "# see 2026-01-02-missing.md\nORCH_THING_TRIAL_UNTIL=2020-01-01\n"
    )
    report = admission.commitments(root=tmp_path)
    assert report["dangling_citations"][0]["record"] == "2026-01-02-missing.md"
    assert report["overdue_without_record"][0]["var"] == "ORCH_THING_TRIAL_UNTIL"
    assert not report["clean"]


def test_format_report_preserves_blocking_and_drainable_diagnostics():
    """The human report must retain every diagnosis that tells an operator what to drain."""
    report = {
        "admitted": 0,
        "total": 1,
        "enforced_total": 1,
        "enforced_failing": ["capability-a"],
        "legacy_debt": ["capability-a"],
        "rows": [
            {
                "capability_id": "capability-a",
                "missing": ["fixture"],
                "checks": {"fixture": {"detail": "add the fixture"}},
            }
        ],
        "findability": {
            "failing": ["capability-a"],
            "total": 1,
            "by_cause": {"unbound": ["capability-a"]},
            "blocking": ["capability-a"],
            "deferred": [],
            "drainable": ["capability-a"],
            "bound_unconsulted_surfaces": ["tick"],
            "consult_sites_drifted": [{"surface": "tick", "why": "missing", "caller": "x.py"}],
            "consult_sites_unverified": [{"surface": "weekly"}],
            "not_checked": "external caller unavailable",
        },
        "consumers": {
            "total": 1,
            "by_class": {
                "acting": [],
                "grace": [],
                "exercise_bound": [],
                "unmeasured": [],
                "not_invoked": [],
                "not_acting": ["capability-a"],
                "prose": [],
                "unresolved": [],
                "undeclared": [],
            },
            "blocking": ["capability-a"],
            "deferred": [],
            "drainable": ["capability-a"],
            "drained": False,
        },
        "commitments": {
            "clean": False,
            "dangling_citations": [{"file": "x.py", "line": 2, "record": "2026-01-02-missing.md"}],
            "overdue_without_record": [
                {"file": "x.py", "line": 3, "var": "ORCH_X_UNTIL", "date": "2020-01-01"}
            ],
        },
    }
    rendered = admission.format_report(report)
    for expected in (
        "ENFORCED FAILURES",
        "surfaces bound but never consulted: tick",
        "DRIFT tick",
        "NOT ACTING",
    ):
        assert expected in rendered


def test_safety_guard_exemption_is_declared_and_narrow():
    """The kill-switch exemption for a CONFINEMENT must stay opt-in, justified, and small.

    A kill switch turns a capability OFF; for a confinement the off state is more dangerous than the
    on state, so demanding one asks for an anti-feature. `agy-runtime-isolation` forced this -- its
    `--add-dir` guard keeps gemini's writes inside the target worktree, and "disabling" it means
    letting an agent write outside its worktree. The risk of any exemption is that it becomes the
    cheap way to clear a red, so this pins the DECLARED SET.

    ASSERTS THE CODE TABLE, NOT THE LEDGER. These declarations used to be applied straight to the
    running instance's `capabilities.json`, which made them machine-local -- green here, absent on a
    fresh checkout -- so this test could only SKIP on CI and the exemption set was never actually
    reviewed anywhere. `capabilities.KNOWN_DECLARATIONS` is the source now, so the set is pinned on
    every machine and widening it shows up in a diff.
    """
    import capabilities

    declared = {
        cid
        for cid, d in capabilities.KNOWN_DECLARATIONS.items()
        if d.get("kill_switch_category") == "safety_guard"
    }
    assert declared == {"agy-runtime-isolation"}, declared
    for cap_id in declared:
        assert str(
            capabilities.KNOWN_DECLARATIONS[cap_id].get("kill_switch_rationale") or ""
        ).strip(), cap_id
    # BOTH parts are required -- the category alone must not satisfy the gate.
    probe = dict(capabilities.KNOWN_DECLARATIONS["agy-runtime-isolation"])
    probe.pop("kill_switch_rationale", None)
    probe.pop("kill_switch", None)
    ok, _ = admission.req_kill_switch(probe, {})
    assert not ok, "category without a rationale must not satisfy the kill-switch requirement"
    # NARROWNESS, control case: `offload` had the identical complaint on the same day and got a REAL
    # switch instead of an exemption. It must stay out of the table, and its switch must still exist
    # in the tree -- `known_controls()` reads the source, so this fails if the guard is deleted.
    assert "offload" not in capabilities.KNOWN_DECLARATIONS
    assert "kill_switch_category" not in capabilities.KNOWN_DECLARATIONS.get("offload", {})
    assert "ORCH_OFFLOAD_DISABLED" in admission.known_controls()
    # DRIFT GUARD: nothing may carry the exemption that the code table does not declare. This is what
    # catches a category typed into a live ledger instead of into the diff.
    ledger = capabilities.load_declared(capabilities.REG)
    stray = {
        cid for cid, cap in ledger.items() if cap.get("kill_switch_category") == "safety_guard"
    } - declared
    assert not stray, f"ledger declares safety_guard for undeclared capabilities: {stray}"


def test_compute_only_category_must_name_a_control_that_exists():
    """The second exemption, and the condition that stops it becoming a rubber stamp.

    A `compute_only` capability takes no action -- stopping it blinds a consumer rather than halting
    anything -- so the real control lives at the consumer that ACTS. "Read-only" is exactly what a
    capability would self-certify to clear a red, so the declaration alone is deliberately NOT
    enough: it must NAME a `control_point`, and that switch must actually be found in the tree.
    """
    import capabilities

    declared = {
        cid
        for cid, d in capabilities.KNOWN_DECLARATIONS.items()
        if d.get("kill_switch_category") == "compute_only"
    }
    assert declared == {"windowed-capacity-policy", "redirect-policy", "feedback-store"}, declared

    controls = admission.known_controls()
    ctx = {"known_controls": controls}
    for cap_id in declared:
        cap = capabilities.KNOWN_DECLARATIONS[cap_id]
        assert str(cap.get("kill_switch_rationale") or "").strip(), cap_id
        assert cap["control_point"] in controls, (cap_id, cap.get("control_point"))
        ok, _ = admission.req_kill_switch(cap, ctx)
        assert ok, cap_id

    # THE ANTI-ABUSE CONDITION: naming a switch that does not exist must FAIL, not pass.
    fake = {
        **capabilities.KNOWN_DECLARATIONS["windowed-capacity-policy"],
        "control_point": "ORCH_NOT_A_REAL_FLAG",
    }
    fake.pop("kill_switch", None)
    ok, detail = admission.req_kill_switch(fake, ctx)
    assert not ok and "not a known switch" in detail, detail
    # ...and the category with no control_point at all must also fail.
    bare = {**capabilities.KNOWN_DECLARATIONS["windowed-capacity-policy"]}
    bare.pop("kill_switch", None)
    bare.pop("control_point", None)
    ok2, _ = admission.req_kill_switch(bare, ctx)
    assert not ok2, "compute_only without a named control must not satisfy the requirement"

    # NARROWNESS: capabilities that DO something are not in this category.
    for acting in ("repo-playbook", "offload", "agy-runtime-isolation"):
        assert (capabilities.KNOWN_DECLARATIONS.get(acting) or {}).get(
            "kill_switch_category"
        ) != "compute_only", acting
    # DRIFT GUARD: same as the safety_guard case -- the ledger may not out-declare the code.
    ledger = capabilities.load_declared(capabilities.REG)
    stray = {
        cid for cid, cap in ledger.items() if cap.get("kill_switch_category") == "compute_only"
    } - declared
    assert not stray, f"ledger declares compute_only for undeclared capabilities: {stray}"


def _findability_ledger(tmp_dir):
    """A SYNTHETIC ledger covering every findability verdict, with controlled registration dates.

    Never the live ledger: it holds 43 rows on this machine and far fewer on a clean runner, so an
    assertion about counts or membership there passes locally and fails in CI. Dates are explicit
    because the whole point of the requirement is that it binds from a cutoff, and `_created_ts`
    reads the earliest `event_history` timestamp.
    """
    import capabilities as caps

    after = admission.FINDABILITY_ENFORCED_FROM + 3600
    before = admission.FINDABILITY_ENFORCED_FROM - 86400
    rows = {
        # Everything except findability is declared, so the only verdict under test is the ninth.
        "t-consulted": dict(bound="asked", when=after),
        "t-stranded": dict(bound="silent", when=after),
        "t-nowhere": dict(bound=None, when=after),
        "t-declared": dict(bound=None, when=after, category=True, rationale=True),
        "t-exercise": dict(bound="asked", when=after, category="exercise", rationale=True),
        "t-category-only": dict(bound=None, when=after, category=True),
        "t-old-nowhere": dict(bound=None, when=before),
    }
    ledger = {}
    for cap_id, spec in rows.items():
        cap = caps._blank_capability(cap_id)
        cap.update(
            {
                "notes": "dedup: checked A/B/C; not present; building new",
                "downstream_consumer": "x.py:consume",
                "learning_sink": "feedback.outcomes",
                "kill_switch": "ORCH_X=0",
                "rollback": "revert PR",
                "trigger_cadence": "daily",
                "event_history": [{"timestamp": spec["when"], "type": "migrated"}],
            }
        )
        if spec.get("category") == "exercise":
            cap["findability_category"] = admission.EXERCISE_CATEGORY
        elif spec.get("category"):
            cap["findability_category"] = admission.FINDABILITY_CATEGORY
        if spec.get("rationale"):
            cap["findability_rationale"] = "a rail invokes it unconditionally; never offered"
        ledger[cap_id] = cap
    path = pathlib.Path(tmp_dir) / "capabilities.json"
    caps.save(ledger, path)
    ctx = {
        "audit_rows": {cap_id: {"reachable": True, "defects": []} for cap_id in rows},
        "fixtures": set(rows),
        "known_controls": set(),
        "bound_surfaces": {
            cap_id: ([spec["bound"]] if spec.get("bound") else []) for cap_id, spec in rows.items()
        },
        "reached_surfaces": {"asked"},
        "consult_reach": {"reached": ["asked"], "bound_unconsulted": ["silent"]},
    }
    return path, ctx


def test_findability_distinguishes_its_three_sub_causes():
    """The verdicts a CALLER receives, per sub-cause — because the fixes are different.

    `bound_nowhere` is fixed by declaring a surface; `bound_to_unconsulted_surface` is fixed by
    binding a surface someone asks at, or by making that surface ask. Collapsing them into one
    "unfindable" licenses the wrong repair, which is why the causes are asserted to DIFFER rather
    than merely to be failures. Asserted through `admit()` and `report()`, the two entry points
    anything outside this module calls — never through `findability_cause` directly.
    """
    with tempfile.TemporaryDirectory(prefix="find-cause-") as td:
        path, ctx = _findability_ledger(td)
        verdicts = {
            cap_id: admission.admit(cap_id, path=path, ctx=ctx)
            for cap_id in (
                "t-consulted",
                "t-stranded",
                "t-nowhere",
                "t-declared",
                "t-exercise",
                "t-category-only",
            )
        }
        ok = {cap_id: v["checks"]["findable"]["ok"] for cap_id, v in verdicts.items()}
        # `t-declared` carries the pre-2026-09-02 exemption and FAILS: the category no longer
        # exempts. `t-exercise` is what replaced it — exercise_bound and bound on a consulted
        # phase — and passes through the ordinary binding check, no special case.
        assert ok == {
            "t-consulted": True,
            "t-stranded": False,
            "t-nowhere": False,
            "t-declared": False,
            "t-exercise": True,
            "t-category-only": False,
        }, ok
        # The two failures must be DISTINGUISHABLE, not just both red.
        causes = {
            cap_id: v["checks"]["findable"]["detail"].split(":")[0]
            for cap_id, v in verdicts.items()
            if not v["checks"]["findable"]["ok"]
        }
        assert causes["t-nowhere"] == "bound_nowhere", causes
        assert causes["t-stranded"] == "bound_to_unconsulted_surface", causes
        assert causes["t-declared"] == "declared_no_surface", causes
        assert len({causes["t-nowhere"], causes["t-stranded"], causes["t-declared"]}) == 3
        # The ended exemption names its own drain, like every other failing cause.
        assert "rail-exercise" in verdicts["t-declared"]["checks"]["findable"]["detail"]
        # The stranded verdict must NAME the surface, or the reader cannot act on it.
        assert "silent" in verdicts["t-stranded"]["checks"]["findable"]["detail"]
        # A category with no rationale must not clear the requirement — both halves are required,
        # the same rule as the two kill-switch categories.
        assert "bound_nowhere" in verdicts["t-category-only"]["checks"]["findable"]["detail"]
        # ...and the aggregate a report reader sees carries the causes AND the drain, so a debt
        # count can never read as "be patient indefinitely".
        #
        # SCOPED TO THE `t-` ROWS ON PURPOSE. Until 2026-09-24 the gate read with the writing
        # `capabilities.load()`, which seeds every `KNOWN_GATES` row into any ledger it opens (a
        # one-row file came back with 15). It reads with `load_declared` now, which seeds nothing,
        # so this file reads as exactly its rows. The scoping stays: the assertion is about this
        # mechanism, and a whole-population one would move whenever the gate table does.
        rep = admission.report(path=path, ctx=ctx)
        find = rep["findability"]
        mine = {cap_id for cap_id in find["failing"] if cap_id.startswith("t-")}
        assert mine == {
            "t-category-only",
            "t-declared",
            "t-nowhere",
            "t-old-nowhere",
            "t-stranded",
        }, mine
        by_cause = {
            cause: [c for c in ids if c.startswith("t-")] for cause, ids in find["by_cause"].items()
        }
        assert by_cause["bound_nowhere"] == [
            "t-category-only",
            "t-nowhere",
            "t-old-nowhere",
        ], by_cause
        assert by_cause["bound_to_unconsulted_surface"] == ["t-stranded"], by_cause
        # EVERY FAILURE MUST BE DRAINABLE. A gate reporting a backlog with no stated way to clear it
        # is a latched gate; `drainable` falls below `failing` the moment a cause has no declared
        # fix, which is the alarm this equality arms.
        assert len(find["drainable"]) == len(find["failing"]), find
        assert set(find["by_cause"]) <= set(find["drain"]), (
            "a failing cause with no declared fix in FINDABILITY_DRAIN — the report would then "
            f"name a backlog it cannot say how to clear: {set(find['by_cause']) - set(find['drain'])}"
        )
        assert find["bound_unconsulted_surfaces"] == ["silent"], find
        assert find["not_checked"], "the requirement must say what it does NOT check"
        assert "heartbeat_reachable" in find["not_checked"], find["not_checked"]


def test_findability_blocks_new_capabilities_and_reports_older_ones_as_debt():
    """Scoped like the gate it joins: block the next mistake, keep the old debt visible.

    A requirement added later is red on arrival for everything that predates it, and this module
    already recorded what happens then — the gate gets switched off and protects nothing. So a row
    registered before the requirement's own cutoff still REPORTS `findable` as missing and does not
    BLOCK, and a row registered after it does both.
    """
    with tempfile.TemporaryDirectory(prefix="find-scope-") as td:
        path, ctx = _findability_ledger(td)
        new = admission.admit("t-nowhere", path=path, ctx=ctx)
        assert "findable" in new["missing"] and "findable" in new["blocking"], new
        # This row is registered an hour after the findability cutoff (2026-08-23), so the only
        # requirement that can be deferred for it is one dated LATER: the tenth part binds from
        # 2026-10-14 and is correctly debt here, not a block. Findability itself must not be.
        assert new["deferred"] == ["consumer_acts"], new

        old = admission.admit("t-old-nowhere", path=path, ctx=ctx)
        assert "findable" in old["missing"], "pre-cutoff debt must still be REPORTED"
        assert "findable" in old["deferred"], old
        assert "findable" not in old["blocking"], "a pre-cutoff row must not block the suite"

        # AND THE SAME SPLIT IN THE AGGREGATE. Scoped to the `t-` rows for the reason given in the
        # test above; and read from `findability`, not from `enforced_failing`, because these
        # synthetic rows have no module so `req_heartbeat` fails them too — a row can be blocking
        # for another reason entirely, and this test is about the ninth requirement's scoping, not
        # about all nine.
        rep = admission.report(path=path, ctx=ctx)
        find = rep["findability"]
        assert {c for c in find["blocking"] if c.startswith("t-")} == {
            "t-nowhere",
            "t-stranded",
            "t-declared",
            "t-category-only",
        }, find["blocking"]
        assert "t-old-nowhere" in find["deferred"], find["deferred"]
        assert "t-old-nowhere" not in find["blocking"], find["blocking"]
        # ...and a row blocking on findability must be in `enforced_failing`, or the gate reports a
        # violation it does not act on.
        assert "t-nowhere" in rep["enforced_failing"], rep["enforced_failing"]
    # THE CUTOFF MUST BE IN THE PAST. `GRANDFATHERED_BEFORE` was first written four days ahead,
    # which grandfathered brand-new capabilities and made the gate check nothing.
    assert admission.FINDABILITY_ENFORCED_FROM <= admission._now()
    assert set(admission.REQUIREMENT_ENFORCED_FROM) <= {n for n, _ in admission.REQUIREMENTS}


def test_unreadable_reach_is_not_evaluated_and_never_a_failure():
    """Three-valued, like every other verdict here — and every failure must name its own fix.

    If `capability_advisor` cannot be read at all, the consult-reach question is UNANSWERABLE.
    Collapsing that into False would fail every bound capability in the catalogue on an ImportError,
    which is a gate red on arrival; collapsing it into True would be a silent pass. So a bound
    capability passes with the reason stated, while `bound_nowhere` still fails, because that
    question needs no reach at all.

    The same test carries the DRAIN-COVERAGE invariant, because the two break together: dropping
    `reach_not_evaluated` from `FINDABLE_OK` both fails a bound capability for an unreadable module
    AND makes the report name a cause `FINDABILITY_DRAIN` has no fix for — a backlog it cannot say
    how to clear, which is this workspace's definition of an already-defective gate.
    """
    with tempfile.TemporaryDirectory(prefix="find-blind-") as td:
        path, ctx = _findability_ledger(td)
        blind = {
            **ctx,
            "reached_surfaces": set(),
            "consult_reach": {"unreadable": "ImportError: no capability_advisor"},
        }
        for cap_id in ("t-consulted", "t-stranded"):
            v = admission.admit(cap_id, path=path, ctx=blind)["checks"]["findable"]
            assert v["ok"], f"{cap_id}: an unreadable advisor must not fail a bound capability: {v}"
            assert "NOT EVALUATED" in v["detail"], v
        nowhere = admission.admit("t-nowhere", path=path, ctx=blind)["checks"]["findable"]
        assert not nowhere["ok"], "bound_nowhere needs no reach and must still fail"
        assert "bound_nowhere" in nowhere["detail"], nowhere

        rep = admission.report(path=path, ctx=blind)
        find = rep["findability"]
        assert set(find["by_cause"]) <= set(find["drain"]), (
            "the report names a failing cause that FINDABILITY_DRAIN has no fix for, so it reports "
            "a backlog it cannot say how to clear: "
            f"{sorted(set(find['by_cause']) - set(find['drain']))}"
        )
        assert len(find["drainable"]) == len(find["failing"]), find


def test_no_capability_is_unofferable_and_every_former_rail_is_exercise_bound():
    """The exemption ended on 2026-09-02; what replaced it is pinned like the kill-switch categories.

    Until that day fifteen rails declared `findability_category: no_surface` and passed findability
    while no surface could offer them — so no consult could trigger them and no verdict could ever
    land. The owner's directive: every capability gets a chance to be exercised, every internal rail
    is offerable in code. So: NOTHING may declare `no_surface` any more (a new rail written from an
    old example fails here, with the fix named by `FINDABILITY_DRAIN`), the former set declares
    `exercise_bound` — pinned by name so a rail cannot slip into the category without review — and
    every one of them is bound on exactly one `rail-exercise:<phase>` surface, the binding whose
    reason is the exercise. Asserted from the CODE tables, since a live ledger is green where it
    was typed and absent on a fresh checkout.
    """
    import capability_advisor as advisor

    tables = (capabilities.KNOWN_DECLARATIONS, capabilities.KNOWN_GATES)
    unofferable = {
        cid
        for table in tables
        for cid, d in table.items()
        if d.get("findability_category") == admission.FINDABILITY_CATEGORY
    }
    assert not unofferable, (
        f"{sorted(unofferable)} declare no_surface, which no longer exempts: "
        + admission.FINDABILITY_DRAIN["declared_no_surface"]
    )
    exercise_bound = {
        cid
        for table in tables
        for cid, d in table.items()
        if d.get("findability_category") == admission.EXERCISE_CATEGORY
    }
    assert exercise_bound == {
        "closer-core",
        "local-loop",
        "opener-core",
        "sync-core",
        "capability-admission-gate",
        "docs-drift-fix-agent",
        "agy-runtime-isolation",
        "capability:reference-sync-hygiene-test-gate",
        "completion-event-lineage",
        "evidence-acquisition",
        "feature-reflection-cli",
        "feedback-store",
        "issue-readiness",
        "live-keepalive-supervisor",
        "local-model-profile-trial",
        "redirect-apply-bootstrap",
        "research-scheduler",
        "research-usage-guard",
        "route-weights-export",
        "comparative-tilt",
        "review-outcomes",
        "rail-exercise-cadence",
        "synthesis-promotion",
        "value-chain-monitor",
    }, exercise_bound
    for cap_id in exercise_bound:
        row = capabilities.KNOWN_DECLARATIONS.get(cap_id) or capabilities.KNOWN_GATES.get(cap_id)
        assert str((row or {}).get("findability_rationale") or "").strip(), cap_id
    bound = advisor.surfaces_binding(sorted(exercise_bound))
    for cap_id in sorted(exercise_bound):
        phases = [s for s in bound.get(cap_id, []) if s.startswith("rail-exercise:")]
        assert len(phases) == 1, (cap_id, bound.get(cap_id), "exactly one exercise phase")
    # Reconciliation can only push the new category into live rows if the fields are declaration-owned.
    for field in ("findability_category", "findability_rationale"):
        assert field in capabilities.DECLARATION_FIELDS, field
    # DRIFT GUARD, same direction as before: a live ledger may not out-declare the code table.
    ledger = capabilities.load_declared(capabilities.REG)
    stray = {
        cid
        for cid, cap in ledger.items()
        if cap.get("findability_category") == admission.EXERCISE_CATEGORY
        and cap.get("status") not in capabilities.NOT_LIVE_STATES
    } - exercise_bound
    assert not stray, f"ledger declares exercise_bound for undeclared capabilities: {stray}"


def test_consult_sites_are_falsifiable_claims_about_real_callers():
    """A declared consult site names a file; this opens it.

    Without this, `CONSULT_SITES` would be prose in a dict — and the requirement it feeds would
    inherit the failure mode this whole module exists to stop. Three states, and only one is a
    failure: verified, unverified (the caller is not on this machine, so no verdict), and DRIFTED
    (the caller is here and no longer names its surface), which is the real regression.
    """
    import capability_advisor as advisor

    reach = advisor.consulting_surfaces()
    assert not reach["drifted"], (
        "a consult site's caller no longer names its surface — update CONSULT_SITES or restore the "
        f"consult: {reach['drifted']}"
    )
    # The in-tree site must verify on EVERY machine, CI included, so this check can never degrade
    # into "everything unverified, nothing checked".
    assert "tick" in reach["verified"], reach["verified"]
    assert advisor.CONSULT_SITES["tick"]["caller"].endswith(
        ".py"
    ), "the in-tree site must be in-tree"
    # Every declared instance must be accounted for in exactly one of the three states.
    accounted = (
        set(reach["reached"])
        | {u["surface"] for u in reach["unverified"]}
        | {d["surface"] for d in reach["drifted"]}
    )
    for key, site in advisor.CONSULT_SITES.items():
        assert str(site.get("how") or "").strip(), f"{key} declares no reason"
        assert set(site.get("instances") or [key]) <= accounted or key in accounted, key
    # A family key is a label for the declaration, not a surface anyone passes.
    keys = advisor.consult_keys()
    assert "repo-audit:phase-1" in keys and "repo-audit:phase-N" not in keys, sorted(keys)


def test_the_gate_admits_itself():
    """Dogfooding, and not for style: a gate exempt from its own rule is the rule being optional."""
    # `admit()` raises ValueError on a capability the ledger has never heard of, so the gate can
    # only be asked about itself where it is registered.
    env_prereq.require(env_prereq.ledger_rows_absent("capability-admission-gate"))
    own = admission.admit("capability-admission-gate")
    assert own["admitted"], f"the admission gate fails its own requirements: {own['missing']}"


# ---------------------------------------------------------------------------------------------
# The tenth part: a declared consumer must resolve in the tree and, for a selected capability, act.
# ---------------------------------------------------------------------------------------------


def _consumer_ctx(tmp_path, *, acted=None, reason="no Brain here", now=None):
    (tmp_path / "x.py").write_text("def consume(report):\n    return report\n")
    return {
        "audit_rows": {},
        "fixtures": set(),
        "module_dir": tmp_path,
        "repo_root": tmp_path,
        "acted_on": acted,
        "acted_on_reason": reason,
        "now": now or admission._now(),
    }


def _consumer_cap(cid, consumer, *, first_invocation=None, category=None):
    cap = capabilities._blank_capability(cid)
    cap["downstream_consumer"] = consumer
    cap["learning_sink"] = "feedback.outcomes"
    if first_invocation:
        cap["event_history"] = [{"timestamp": first_invocation, "type": "invocation"}]
    if category:
        cap["findability_category"] = category
    return cap


def test_consumer_acts_needs_a_symbol_this_tree_can_find(tmp_path):
    """Prose passed the fifth part for two months; a symbol can be checked, prose cannot."""
    ctx = _consumer_ctx(tmp_path)
    ok, detail = admission.req_consumer_acts(
        _consumer_cap("t-prose", "the weekly review and the closer"), ctx
    )
    assert not ok and "prose" in detail
    ok, detail = admission.req_consumer_acts(_consumer_cap("t-missing", "x.py:vanish"), ctx)
    assert not ok and "x.py:vanish" in detail
    ok, detail = admission.req_consumer_acts(_consumer_cap("t-ok", "x.py:consume"), ctx)
    # No Brain in this context: unmeasured is a word, never a zero, and never a failure.
    assert ok and "unmeasured" in detail
    # The whole path, not the leaf: a `consume` on another class or at top level is not
    # `Expected.consume`, and a dotted path through a function is nothing.
    (tmp_path / "x.py").write_text(
        "class Other:\n    def consume(self):\n        return 1\n\n\ndef consume():\n    return 2\n"
    )
    ok, _ = admission.req_consumer_acts(_consumer_cap("t-leaf", "x.py:Expected.consume"), ctx)
    assert not ok
    ok, _ = admission.req_consumer_acts(_consumer_cap("t-path", "x.py:Other.consume"), ctx)
    assert ok
    ok, _ = admission.req_consumer_acts(_consumer_cap("t-top", "x.py:consume"), ctx)
    assert ok
    ok, _ = admission.req_consumer_acts(_consumer_cap("t-deep", "x.py:consume.inner"), ctx)
    assert not ok
    # A declaration cannot walk out of the search root.
    (tmp_path.parent / "outside.py").write_text("def consume():\n    return 3\n")
    ok, detail = admission.req_consumer_acts(
        _consumer_cap("t-escape", "../outside.py:consume"), ctx
    )
    assert not ok and "not found" in detail


def test_consumer_acts_fails_a_declared_consumer_that_never_acted(tmp_path):
    now = admission._now()
    old = now - admission.CONSUMER_GRACE_SECONDS - 86400
    fresh = now - 3 * 86400
    acted = {"t-never": 0, "t-grace": 0, "t-acting": 5, "t-rail": 0}
    ctx = _consumer_ctx(tmp_path, acted=acted, now=now)
    ok, detail = admission.req_consumer_acts(
        _consumer_cap("t-never", "x.py:consume", first_invocation=old), ctx
    )
    assert not ok and "not acting" in detail and "trailing window" in detail
    ok, detail = admission.req_consumer_acts(
        _consumer_cap("t-grace", "x.py:consume", first_invocation=fresh), ctx
    )
    assert ok and "grace" in detail
    ok, detail = admission.req_consumer_acts(
        _consumer_cap("t-acting", "x.py:consume", first_invocation=old), ctx
    )
    assert ok and "acted on by 5" in detail and "not verified" in detail
    ok, detail = admission.req_consumer_acts(
        _consumer_cap(
            "t-rail", "x.py:consume", first_invocation=old, category=admission.EXERCISE_CATEGORY
        ),
        ctx,
    )
    assert ok and "exercise" in detail
    # Deliberate break, in place: take the monitor's count away and the same never-acted row reads
    # as unmeasured and passes — which is exactly why "unmeasured" must stay a distinct word.
    ok, detail = admission.req_consumer_acts(
        _consumer_cap("t-never", "x.py:consume", first_invocation=old),
        _consumer_ctx(tmp_path, acted=None, now=now),
    )
    assert ok and "unmeasured" in detail


def test_consumer_acts_binds_from_its_date_and_reports_older_rows_as_debt(tmp_path):
    """A requirement added later is red on arrival for the whole catalogue unless it is dated."""
    ctx = _consumer_ctx(tmp_path)
    ledger = {}
    for cid, created in (
        ("t-old", admission.CONSUMER_ACTS_ENFORCED_FROM - 86400),
        ("t-new", admission.CONSUMER_ACTS_ENFORCED_FROM + 3600),
    ):
        cap = _consumer_cap(cid, "the weekly review")  # prose: fails the static step
        cap["event_history"] = [{"timestamp": created, "type": "registered"}]
        ledger[cid] = cap
    old = admission.admit("t-old", ctx=ctx, ledger=ledger)
    new = admission.admit("t-new", ctx=ctx, ledger=ledger)
    assert "consumer_acts" in old["missing"] and "consumer_acts" in old["deferred"]
    assert "consumer_acts" not in old["blocking"]
    assert "consumer_acts" in new["blocking"]
    assert admission.CONSUMER_ACTS_ENFORCED_FROM <= admission._now()
    rep = admission.consumer_report(ledger, ctx, [old, new])
    assert rep["by_class"]["prose"] == ["t-old", "t-new"]
    assert rep["drainable"] == ["t-new", "t-old"] and not rep["drained"]  # sorted
    assert rep["blocking"] == ["t-new"] and rep["deferred"] == ["t-old"]


def test_consumer_report_excludes_waived_rows_and_names_the_drained_states(tmp_path, monkeypatch):
    ctx = _consumer_ctx(tmp_path)
    ledger = {}
    cap = _consumer_cap("t-waived", "the weekly review")
    cap["event_history"] = [
        {"timestamp": admission.CONSUMER_ACTS_ENFORCED_FROM + 3600, "type": "registered"}
    ]
    ledger["t-waived"] = cap
    monkeypatch.setitem(
        admission.WAIVERS, "t-waived", {"expires": admission._now() + 3600, "reason": "test"}
    )
    row = admission.admit("t-waived", ctx=ctx, ledger=ledger)
    assert "consumer_acts" in row["blocking"] and not row["enforced"]
    rep = admission.consumer_report(ledger, ctx, [row])
    assert rep["blocking"] == [], "a waived row cannot fail the suite, so it is not blocking"
    # Drained is a statement about what is absent; the sentence names every passing state so a
    # catalogue of never-invoked rows is not read as one that has acted.
    unmeasured = _consumer_cap("t-unmeasured", "x.py:consume")
    row = admission.admit("t-unmeasured", ctx=ctx, ledger={"t-unmeasured": unmeasured})
    cons = admission.consumer_report({"t-unmeasured": unmeasured}, ctx, [row])
    assert cons["drained"] and cons["by_class"]["unmeasured"] == ["t-unmeasured"]
    text = admission.format_report(
        {
            "admitted": 1,
            "total": 1,
            "enforced_total": 0,
            "enforced_failing": [],
            "legacy_debt": [],
            "rows": [row],
            "findability": {},
            "consumers": cons,
            "commitments": {"clean": True, "dangling_citations": [], "overdue_without_record": []},
        }
    )
    drained_line = next(line for line in text.splitlines() if "none is prose" in line)
    assert "unmeasured 1" in drained_line and "has acted" not in drained_line


def _run_standalone_check(check, verdicts) -> None:
    """Replay unchanged, or supply this gate's two disposable pytest fixtures.

    The script runner has no pytest fixture resolver. Never turn an unsupported
    dependency or fixture error into a pass/skip, and never borrow machine state.
    Normal pytest still resolves the original check signatures itself.
    """
    if check.__name__ in verdicts:
        env_prereq.run_or_replay(check, verdicts)
        return
    parameters = inspect.signature(check).parameters
    if not parameters:
        env_prereq.run_or_replay(check, verdicts)
        return
    unsupported = [
        name
        for name, parameter in parameters.items()
        if name not in {"tmp_path", "monkeypatch"}
        or parameter.kind
        not in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
    ]
    if unsupported:
        raise TypeError("unsupported standalone fixtures: " + ", ".join(unsupported))
    import pytest

    # Keep a nested root: the confinement test deliberately writes a sibling
    # outside tmp_path, which must also disappear at the end of this check.
    with tempfile.TemporaryDirectory(prefix="admission-check-") as scratch:
        tmp_path = pathlib.Path(scratch) / "tmp"
        tmp_path.mkdir()
        with pytest.MonkeyPatch.context() as monkeypatch:
            fixtures = {"tmp_path": tmp_path, "monkeypatch": monkeypatch}
            check(**{name: fixtures[name] for name in parameters})


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    # verify.py hands over the verdicts its pytest run just reached on these same checks, so they
    # are reported rather than executed twice; see env_prereq.recorded_verdicts. Run by hand, with
    # no verdicts, every check executes here.
    verdicts = env_prereq.recorded_verdicts(sys.argv, __file__)
    from_pytest = [fn.__name__ for fn in tests if fn.__name__ in verdicts]
    failures, skipped = [], []
    for fn in tests:
        via = "  (pytest verdict, this run)" if fn.__name__ in verdicts else ""
        try:
            _run_standalone_check(fn, verdicts)
            print(f"  OK   {fn.__name__}{via}")
        # A skip is not a pass and not a failure. Catching it BEFORE AssertionError matters:
        # MissingPrerequisite is a SkipTest, not an AssertionError, so an uncaught one would
        # crash this runner — and printing it as OK would be worse, because the count would
        # then claim coverage this machine cannot provide.
        except env_prereq.MissingPrerequisite as exc:
            skipped.append((fn.__name__, str(exc)))
            print(f"  SKIP {fn.__name__}{via}")
            print(f"       {env_prereq.PREREQ_ABSENT_MARK} {str(exc)[:400]}")
        except AssertionError as exc:
            failures.append(fn.__name__)
            print(f"  FAIL {fn.__name__}{via}")
            # 400 chars cut the absent-module diagnostic in half — a truncated explanation of WHY
            # a row looks unimplemented is the same defect as no explanation, so the cap is set
            # above the longest message any check here produces rather than at a round number.
            print(f"       {str(exc)[:2000]}")
    if failures:
        print(f"\n{len(failures)} of {len(tests)} admission checks FAILED")
        return 1
    if skipped:
        # Green, and saying exactly what did not run. verify.py greps the mark and counts it
        # against a ceiling, so this can never quietly become the whole file.
        print(
            f"\n{len(tests) - len(skipped)} of {len(tests)} admission checks passed, "
            f"{len(skipped)} skipped: " + "; ".join(f"{n} ({r[:80]})" for n, r in skipped)
        )
        return 0
    rep = admission.report()
    print(
        f"\nall {len(tests)} admission checks passed — "
        f"{rep['enforced_total']} enforced, {len(rep['legacy_debt'])} legacy debt, "
        f"commitments clean"
        + (
            f" ({len(from_pytest)} of {len(tests)} verdicts from this run's pytest)"
            if from_pytest
            else ""
        )
    )
    return 0


def _deadline_evidence(monkeypatch, tmp_path, *, action_day, now_day):
    import feedback
    import value_chain_monitor as monitor

    first = 1700000000
    now = first + now_day * 86400
    edge = {"capability_id": "t-deadline", "accepted": 1, "created_ts": first + action_day * 86400}
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda db, since, until: {
            "edges": [edge] if since <= edge["created_ts"] <= until else [],
            "errors": [],
        },
    )
    monkeypatch.setattr(
        monitor,
        "outcome_counts",
        lambda cid, own: {"acted_on": sum(e.get("accepted") == 1 for e in own)},
    )
    admission._ACTED_ON_CACHE.clear()
    cap = _consumer_cap("t-deadline", "x.py:consume", first_invocation=first)
    ctx = _consumer_ctx(tmp_path, now=now)
    ctx.update(admission.acted_on_context({"t-deadline": cap}, now=now))
    return admission.consumer_class(cap, ctx)


def test_consumer_acting_is_the_trailing_window_not_a_first_invocation_deadline(
    monkeypatch, tmp_path
):
    # An act on day 15 counts: the 14-day deadline after first invocation is gone (owner
    # decision 2026-10-17, M1 restated); acting is read from the monitor's rolling window.
    category, ok, _ = _deadline_evidence(monkeypatch, tmp_path, action_day=15, now_day=16)
    assert category == "acting" and ok


def test_an_act_outside_the_trailing_window_is_not_acting_now(monkeypatch, tmp_path):
    # Day 1's act is outside a 90-day window read on day 100: the row is not acting NOW, which is
    # the renewal currency, and the label says trailing window, never NEVER ACTED.
    category, ok, detail = _deadline_evidence(monkeypatch, tmp_path, action_day=1, now_day=100)
    assert category == "not_acting" and not ok and "trailing window" in detail


def test_declared_consumers_resolve_in_the_tree():
    """A reviewed binding names defined rails; an absent consumer stays explicit debt."""
    failures = {}
    # Inspect every source: merging tables first could hide a broken declaration behind an overlay.
    for source, declarations in (
        ("KNOWN_GATES", capabilities.KNOWN_GATES),
        ("KNOWN_DECLARATIONS", capabilities.KNOWN_DECLARATIONS),
        ("KNOWN_EXISTING_DECLARATIONS", capabilities.KNOWN_EXISTING_DECLARATIONS),
    ):
        for cid, declaration in declarations.items():
            if (
                "downstream_consumer" not in declaration
                and declaration.get("consumer_missing") is not True
            ):
                continue
            resolution = admission.consumer_resolution(declaration)
            if declaration.get("consumer_missing") is True:
                assert str(
                    declaration.get("notes") or ""
                ).strip(), f"{source}:{cid}: explain the absent consumer"
                consumer = declaration.get("downstream_consumer")
                notes = declaration.get("notes")
                assert (
                    isinstance(consumer, str) and consumer.strip()
                ), f"{source}:{cid}: retain the absent consumer declaration"
                assert (
                    isinstance(notes, str) and notes.strip()
                ), f"{source}:{cid}: explain the absent consumer"
                cls, ok, detail = admission.consumer_class(declaration, {})
                assert cls == "consumer_missing" and not ok, (source, cid, detail)
                continue
            if not resolution["tokens"] or resolution["unresolved"]:
                failures[f"{source}:{cid}"] = resolution
    assert not failures, failures


def test_declared_consumer_check_cannot_hide_a_broken_gate_behind_an_overlay():
    """Neither an overlay nor a missing-consumer flag may hide an invalid declaration."""
    cid = "route-weights-export"
    valid = {"downstream_consumer": "route_weights_export.py:publish_document"}
    # Keep the original gate-table control separate from the broader declaration
    # scan below.  It is the direct regression for an overlay hiding a broken gate.
    for broken in ("the export publisher", "route_weights_export.py:no_such_consumer"):
        with (
            patch.dict(capabilities.KNOWN_GATES, {cid: {"downstream_consumer": broken}}),
            patch.dict(capabilities.KNOWN_DECLARATIONS, {cid: valid}),
        ):
            try:
                test_declared_consumers_resolve_in_the_tree()
            except AssertionError as exc:
                assert f"KNOWN_GATES:{cid}" in str(exc), str(exc)
            else:
                raise AssertionError(f"the consumer check accepted a broken gate: {broken}")

    sources = (
        ("KNOWN_DECLARATIONS", capabilities.KNOWN_DECLARATIONS),
        ("KNOWN_EXISTING_DECLARATIONS", capabilities.KNOWN_EXISTING_DECLARATIONS),
    )
    for source, declarations in sources:
        for broken in ("the export publisher", "route_weights_export.py:no_such_consumer"):
            with (
                patch.dict(capabilities.KNOWN_GATES, {cid: valid}),
                patch.dict(capabilities.KNOWN_DECLARATIONS, {cid: valid}),
                patch.dict(capabilities.KNOWN_EXISTING_DECLARATIONS, {cid: valid}),
                patch.dict(declarations, {cid: {"downstream_consumer": broken}}),
            ):
                try:
                    test_declared_consumers_resolve_in_the_tree()
                except AssertionError as exc:
                    assert f"{source}:{cid}" in str(exc), str(exc)
                else:
                    raise AssertionError(
                        f"the consumer check accepted a broken declaration: {source}:{cid}: {broken}"
                    )

    cid = "docs-drift-fix-agent"
    reviewed = dict(capabilities.KNOWN_DECLARATIONS[cid])
    for source, declarations in sources:
        incomplete = [
            {key: value for key, value in reviewed.items() if key != "downstream_consumer"},
            *(
                {**reviewed, "downstream_consumer": value}
                for value in (None, "", "  ", True, 1, ["external repair"], {"rail": "absent"})
            ),
            *(
                {**reviewed, "notes": value}
                for value in (None, "", "  ", True, 1, ["no rail"], {"reason": "absent"})
            ),
        ]
        for declaration in incomplete:
            with patch.dict(declarations, {cid: declaration}):
                try:
                    test_declared_consumers_resolve_in_the_tree()
                except AssertionError as exc:
                    assert f"{source}:{cid}" in str(exc), str(exc)
                else:
                    raise AssertionError(
                        f"the consumer check accepted incomplete reviewed absence: {source}:{cid}"
                    )


def test_feature_scan_declared_consumer_applies_the_scan_output():
    """The binding must read the scan result: the preflight's dedup step names its findings
    (owner decision 2026-12-10), and `apply_scan` still persists them when --apply is passed."""
    import feature_scan
    import features

    declaration = capabilities.KNOWN_DECLARATIONS["feature-scan"]
    resolution = admission.consumer_resolution(declaration)
    assert resolution["resolved"] == [
        "value_chain_monitor.py:new_module_chain",
        "capability_admission.py:existing_structures",
        "feature_scan.py:apply_scan",
    ], resolution
    assert not resolution["unresolved"], resolution
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        registry = root / "features.json"
        registry.write_text("{}\n")
        (root / "sample.py").write_text('"""Reusable sample."""\ndef _selftest():\n    pass\n')
        found = admission.existing_structures(
            {"capability_id": "capability:sample-thing"}, root=root, registry_path=registry
        )
        assert [m["name"] for m in found["matches"]] == ["sample"], found
        assert features.load(registry) == {}, "the dedup read must never write the registry"
        with patch.object(feature_scan, "_capability_heartbeat"):
            report = feature_scan.scan(path=registry, root=root)
        result = feature_scan.apply_scan(report, dry_run=False, path=registry)
        assert result == {"recorded": ["sample"], "dry_run": False}, result
        recorded = features.load(registry)["sample"]
        assert recorded["module"] == "sample.py", recorded
        assert recorded["maturity"] == "ad-hoc", recorded


def test_missing_consumer_declaration_survives_reconciliation_without_acceptance():
    """The diagnostic field must reach the ledger without granting acting or lifecycle credit."""
    cid = "docs-drift-fix-agent"
    before = capabilities._blank_capability(cid)
    before.update(status="active", downstream_consumer="old prose")
    before["event_history"] = [{"type": "invocation", "timestamp": 1}]
    ledger = {cid: before}
    assert capabilities._reconcile_known_declarations(ledger, 2)
    row = ledger[cid]
    assert row["consumer_missing"] is True
    assert row["status"] == "active"
    assert row["outcome_links"] == []
    cls, ok, detail = admission.consumer_class(row, {})
    assert cls == "consumer_missing" and not ok, detail
    unreviewed = {key: value for key, value in row.items() if key != "consumer_missing"}
    cls, ok, detail = admission.consumer_class(unreviewed, {})
    assert cls == "prose" and not ok, detail
    assert row["event_history"][0] == {"type": "invocation", "timestamp": 1}
    assert not capabilities._reconcile_known_declarations(ledger, 3)

    # Missing consumers are findings, not waivers. Even an exercise-bound declaration must
    # remain visible as debt before the cutoff and block admission after it.
    ctx = {"audit_rows": {}, "fixtures": set()}
    for created, enforced in (
        (admission.CONSUMER_ACTS_ENFORCED_FROM - 86400, False),
        (admission.CONSUMER_ACTS_ENFORCED_FROM + 3600, True),
    ):
        dated = {
            **row,
            "event_history": [{"timestamp": created, "type": "registered"}],
        }
        dated_ledger = {cid: dated}
        verdict = admission.admit(cid, ctx=ctx, ledger=dated_ledger)
        assert not verdict["checks"]["consumer_acts"]["ok"], verdict
        assert ("consumer_acts" in verdict["blocking"]) is enforced, verdict
        assert ("consumer_acts" in verdict["deferred"]) is not enforced, verdict
        consumers = admission.consumer_report(dated_ledger, ctx, [verdict])
        assert consumers["by_class"]["consumer_missing"] == [cid], consumers
        assert consumers["by_class"]["prose"] == [], consumers
        assert consumers["drainable"] == [cid] and not consumers["drained"], consumers
        assert consumers["blocking"] == ([cid] if enforced else []), consumers
        assert consumers["deferred"] == ([] if enforced else [cid]), consumers
        assert consumers["by_class"]["acting"] == [], consumers
        unreviewed_dated = {key: value for key, value in dated.items() if key != "consumer_missing"}
        unreviewed_ledger = {cid: unreviewed_dated}
        unreviewed_verdict = admission.admit(cid, ctx=ctx, ledger=unreviewed_ledger)
        consumers = admission.consumer_report(unreviewed_ledger, ctx, [unreviewed_verdict])
        assert consumers["by_class"]["prose"] == [cid], consumers
        assert consumers["by_class"]["consumer_missing"] == [], consumers
        assert consumers["drainable"] == [cid] and not consumers["drained"], consumers
        assert consumers["blocking"] == ([cid] if enforced else []), consumers
        assert consumers["deferred"] == ([] if enforced else [cid]), consumers
        assert consumers["by_class"]["acting"] == [], consumers
        assert dated["status"] == "active" and dated["outcome_links"] == []


def test_original_offload_prose_is_reconciled_without_lifecycle_or_credit_changes():
    """The source599 offload row must not vanish outside both declaration tables."""
    before = capabilities._blank_capability("offload")
    before.update(status="generated", downstream_consumer="the run consuming offload output")
    before["event_history"] = [{"type": "invocation", "timestamp": 1}]
    ledger = {"offload": before}
    assert capabilities._reconcile_known_declarations(ledger, 2)
    row = ledger["offload"]
    resolution = admission.consumer_resolution(row)
    assert resolution["tokens"] and not resolution["unresolved"], resolution
    assert row["status"] == "generated"
    assert row["outcome_links"] == []
    assert row["event_history"][0] == {"type": "invocation", "timestamp": 1}
    assert not capabilities._reconcile_known_declarations(ledger, 3)


def test_reviewed_absence_stays_missing_even_with_a_resolvable_token():
    cid = "reviewed-absence"
    now = admission.CONSUMER_ACTS_ENFORCED_FROM + 86400
    contexts = (
        ({}, {}, "unmeasured"),
        ({}, {"acted_on": {cid: 1}}, "acting"),
        ({}, {"acted_on": {cid: 0}}, "not_invoked"),
        (
            {"event_history": [{"type": "invocation", "timestamp": now}]},
            {"acted_on": {cid: 0}, "now": now},
            "grace",
        ),
        ({"findability_category": admission.EXERCISE_CATEGORY}, {}, "exercise_bound"),
    )
    for consumer in ("the external repair issues", "merge_guard.py:evaluate_merge_gate"):
        for fields, ctx, accepted_class in contexts:
            cap = {
                "capability_id": cid,
                "downstream_consumer": consumer,
                "consumer_missing": True,
                **fields,
            }
            cls, ok, detail = admission.consumer_class(cap, ctx)
            assert cls == "consumer_missing", detail
            assert not ok, detail
            assert not admission.req_consumer_acts(cap, ctx)[0]

            # Prove each context could grant credit if reviewed absence were ignored.
            unmarked = {key: value for key, value in cap.items() if key != "consumer_missing"}
            cls, ok, detail = admission.consumer_class(unmarked, ctx)
            if admission.consumer_tokens(consumer):
                assert cls == accepted_class and ok, detail
            else:
                assert cls == "prose" and not ok, detail


def test_consumer_report_counts_reviewed_absence_without_granting_acceptance():
    reason = "External repair output has no local consumer or handover rail."
    ledger = {
        "absent": {
            "downstream_consumer": "external repair issues",
            "consumer_missing": True,
            "notes": f"  {reason}  ",
        },
        "broken": {"downstream_consumer": "missing_module.py:missing_consumer"},
    }
    rows = [
        {"capability_id": cid, "blocking": ["consumer_acts"], "deferred": [], "enforced": True}
        for cid in ledger
    ]
    consumers = admission.consumer_report(ledger, {}, rows)
    cls, ok, detail = admission.consumer_class(ledger["absent"], {})
    assert cls == "consumer_missing" and not ok
    assert detail.endswith(reason), detail
    assert consumers["by_class"]["prose"] == []
    assert consumers["by_class"]["consumer_missing"] == ["absent"]
    assert consumers["reviewed_absences"] == {"absent": reason}
    assert consumers["by_class"]["unresolved"] == ["broken"]
    assert consumers["drainable"] == ["absent", "broken"]
    assert consumers["blocking"] == ["absent", "broken"]
    assert not consumers["drained"]
    report = {
        "total": 2,
        "admitted": 0,
        "enforced_total": 2,
        "enforced_failing": [],
        "legacy_debt": [],
        "rows": [],
        "consumers": consumers,
        "commitments": {"clean": True, "dangling_citations": [], "overdue_without_record": []},
    }
    rendered = admission.format_report(report)
    assert "0 of 2 declare a consumer this tree can find" in rendered
    assert "prose 0, missing 2" in rendered
    assert "reviewed absent 1, unresolved 1" in rendered
    assert "DRAINABLE 2" in rendered
    assert [line.strip() for line in rendered.splitlines() if "REVIEWED ABSENT" in line] == [
        f"REVIEWED ABSENT absent: {reason}"
    ]

    # Older report snapshots still render, and rows without notes retain their declaration.
    consumers.pop("reviewed_absences")
    assert "REVIEWED ABSENT absent\n" in admission.format_report(report)
    for notes in (None, "", "  \n  "):
        ledger["absent"]["notes"] = notes
        assert admission.consumer_report(ledger, {}, rows)["reviewed_absences"] == {
            "absent": "external repair issues"
        }
        cls, ok, detail = admission.consumer_class(ledger["absent"], {})
        assert cls == "consumer_missing" and not ok
        assert detail.endswith("external repair issues"), detail
    ledger["absent"].pop("notes")

    # The text inventory must follow the reviewed findings, rather than all missing symbols,
    # and disappear once a consumer declaration replaces that reviewed absence.
    ledger["absent"] = {"downstream_consumer": "merge_guard.py:evaluate_merge_gate"}
    report["consumers"] = admission.consumer_report(ledger, {}, rows)
    assert report["consumers"]["reviewed_absences"] == {}
    rendered = admission.format_report(report)
    assert "prose 0, missing 1" in rendered
    assert "reviewed absent 0, unresolved 1" in rendered
    assert "REVIEWED ABSENT" not in rendered


def test_unmarked_prose_and_undeclared_consumer_are_still_rejected():
    cls, ok, _ = admission.consumer_class({"downstream_consumer": "some reader"}, {})
    assert cls == "prose" and not ok
    cls, ok, _ = admission.consumer_class({"consumer_missing": True}, {})
    assert cls == "undeclared" and not ok


def test_cli_consumer_declaration_check_requires_nonempty_live_ledger(tmp_path):
    """The owner's sync check rejects empty/prose/broken data independently of acting."""
    cid = "issue599-cli-consumer"
    cap = capabilities._blank_capability(cid)
    cap.update(status="active", downstream_consumer="merge_guard.py:evaluate_merge_gate")
    cap["event_history"] = [
        {"type": "migrated", "timestamp": 1},
        {"type": "invocation", "timestamp": 1},
    ]
    absent = {
        **cap,
        "capability_id": "issue599-cli-absent",
        "consumer_missing": True,
        "downstream_consumer": "Reviewed absence of a local handover rail.",
    }
    historical = {**cap, "status": "retired", "downstream_consumer": "old prose"}
    cases = [
        ({}, 1, "no live capabilities in the ledger"),
        ({cid: historical}, 1, "no live capabilities in the ledger"),
        ({cid: cap}, 0, ""),
        ({absent["capability_id"]: absent}, 0, ""),
        ({cid: cap, absent["capability_id"]: absent}, 0, ""),
        ({cid: cap, "retired": historical}, 0, ""),
    ]
    for consumer in ("old prose", "no_such_module.py:consume", ""):
        cases.append(({cid: {**cap, "downstream_consumer": consumer}}, 1, cid))
    path = tmp_path / "capabilities.json"
    with (
        patch.object(capabilities, "REG", path),
        patch.object(
            admission,
            "_context",
            return_value={
                "audit_rows": {},
                "fixtures": set(),
                "acted_on": {cid: 0},
                "now": admission.CONSUMER_ACTS_ENFORCED_FROM + 86400,
            },
        ),
        patch.object(admission, "_capability_heartbeat"),
        patch(
            "capability_activation_audit.heartbeat_reachable", return_value={"status": "no_caller"}
        ),
        patch.object(
            admission,
            "commitments",
            return_value={"clean": True, "dangling_citations": [], "overdue_without_record": []},
        ),
    ):
        for ledger, expected_status, reason in cases:
            path.write_text(
                json.dumps({"schema_version": capabilities.SCHEMA_VERSION, "capabilities": ledger})
            )
            before = path.read_bytes()
            for flag in ("--check-consumer-declarations", "--check-consumer-sync"):
                for extra in ([], ["--json"]):
                    output, errors = io.StringIO(), io.StringIO()
                    argv = ["capability_admission.py", flag, *extra]
                    with patch.object(sys, "argv", argv):
                        with redirect_stdout(output), redirect_stderr(errors):
                            assert admission.main() == expected_status, (ledger, flag, extra)
                    assert errors.getvalue() == (
                        f"consumer declaration check failed: {reason}\n" if reason else ""
                    )
                    if extra:
                        report = json.loads(output.getvalue())
                        assert report["consumers"]["total"] == sum(
                            row["status"] not in capabilities.NOT_LIVE_STATES
                            for row in ledger.values()
                        )
                        # Neither reviewed absence nor a real symbol grants acting/admission credit.
                        assert all(
                            not row["checks"]["consumer_acts"]["ok"] for row in report["rows"]
                        )
                    else:
                        assert "CONSUMERS (10th):" in output.getvalue()
                        assert "CONSUMER SYNC:" in output.getvalue()
                    assert path.read_bytes() == before

        # A declared capability with stale persisted consumer text reconciles in memory for
        # CONSUMERS, but fails the sync check until a writing load persists the declaration.
        declared_cid = "route-weights-export"
        stale_declared = capabilities._blank_capability(declared_cid)
        stale_declared.update(
            {
                **capabilities.KNOWN_GATES[declared_cid],
                "downstream_consumer": "old persisted prose",
                "expiry": admission._now() + 86400 * 30,
            }
        )
        stale_declared["event_history"] = [{"type": "gate_registered", "timestamp": 1}]
        path.write_text(
            json.dumps(
                {
                    "schema_version": capabilities.SCHEMA_VERSION,
                    "capabilities": {declared_cid: stale_declared},
                }
            )
        )
        before_sync = path.read_bytes()
        for flag in ("--check-consumer-declarations", "--check-consumer-sync"):
            output, errors = io.StringIO(), io.StringIO()
            with patch.object(sys, "argv", ["capability_admission.py", flag, "--json"]):
                with redirect_stdout(output), redirect_stderr(errors):
                    assert admission.main() == 1
            unsynced = json.loads(output.getvalue())
            assert unsynced["consumers"]["by_class"]["prose"] == []
            assert unsynced["consumer_sync"]["pending"] == {declared_cid: ["downstream_consumer"]}
            assert errors.getvalue() == f"consumer declaration check failed: {declared_cid}\n"
            assert path.read_bytes() == before_sync

        loaded = capabilities.load(path)
        assert loaded[declared_cid]["status"] not in capabilities.NOT_LIVE_STATES
        assert (
            loaded[declared_cid]["downstream_consumer"]
            == capabilities.KNOWN_GATES[declared_cid]["downstream_consumer"]
        )
        after_sync = path.read_bytes()
        assert after_sync != before_sync
        for flag in ("--check-consumer-declarations", "--check-consumer-sync"):
            output, errors = io.StringIO(), io.StringIO()
            with patch.object(sys, "argv", ["capability_admission.py", flag, "--json"]):
                with redirect_stdout(output), redirect_stderr(errors):
                    assert admission.main() == 0
            synced = json.loads(output.getvalue())
            assert any(r["capability_id"] == declared_cid for r in synced["rows"])
            assert synced["consumer_sync"]["pending"] == {}
            assert errors.getvalue() == ""
            assert path.read_bytes() == after_sync

        # Ordinary diagnostic reports retain their exit status even with an empty ledger.
        path.write_text(
            json.dumps({"schema_version": capabilities.SCHEMA_VERSION, "capabilities": {}})
        )
        with patch.object(sys, "argv", ["capability_admission.py"]):
            with redirect_stdout(io.StringIO()):
                assert admission.main() == 0

    for other_mode in (["--selftest"], ["--commitments"], ["--preflight", "{}"]):
        argv = ["capability_admission.py", "--check-consumer-declarations", *other_mode]
        errors = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stderr(errors):
            try:
                admission.main()
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError(f"non-report mode bypassed consumer check: {other_mode}")
        assert "requires the live-ledger report" in errors.getvalue()


def test_reconciliation_clears_reviewed_absence_when_consumer_is_replaced():
    cid = "issue599-consumer-transition"
    cap = capabilities._blank_capability(cid)
    cap.update(status="active", downstream_consumer="external repair issues", consumer_missing=True)
    cap["event_history"] = [{"type": "invocation", "timestamp": 1}]
    ledger = {cid: cap}
    with patch.dict(
        capabilities.KNOWN_EXISTING_DECLARATIONS,
        {cid: {"downstream_consumer": "merge_guard.py:evaluate_merge_gate"}},
    ):
        assert capabilities._reconcile_known_declarations(ledger, 2)
        assert "consumer_missing" not in cap
        assert admission.consumer_resolution(cap)["resolved"]
        assert admission.consumer_class(cap, {})[0] != "consumer_missing"
        assert cap["status"] == "active" and cap["outcome_links"] == []
        assert cap["event_history"][0] == {"type": "invocation", "timestamp": 1}
        assert cap["event_history"][-1]["changed_fields"] == [
            "consumer_missing",
            "downstream_consumer",
        ]
        assert not capabilities._reconcile_known_declarations(ledger, 3)


def test_reconciliation_preserves_explicit_missing_consumer_values():
    cid = "issue599-explicit-missing"
    for explicit in (True, False):
        cap = capabilities._blank_capability(cid)
        cap.update(downstream_consumer="old prose", consumer_missing=not explicit)
        with patch.dict(
            capabilities.KNOWN_EXISTING_DECLARATIONS,
            {
                cid: {
                    "downstream_consumer": "merge_guard.py:evaluate_merge_gate",
                    "consumer_missing": explicit,
                }
            },
        ):
            assert capabilities._reconcile_known_declarations({cid: cap}, 2)
            assert cap["consumer_missing"] is explicit


def test_declaration_without_consumer_ownership_does_not_clear_reviewed_absence():
    cid = "issue599-unowned-consumer"
    cap = capabilities._blank_capability(cid)
    cap.update(downstream_consumer="old prose", consumer_missing=True)
    with patch.dict(capabilities.KNOWN_EXISTING_DECLARATIONS, {cid: {"notes": "updated note"}}):
        assert capabilities._reconcile_known_declarations({cid: cap}, 2)
        assert cap["consumer_missing"] is True


def test_consumer_report_reconciles_source_inventory_without_writing_the_ledger(tmp_path):
    """A report over stale rows must retain exactly the source's reviewed absences."""
    declarations = {
        cid: declaration
        for cid, declaration in {
            **capabilities.KNOWN_GATES,
            **capabilities.KNOWN_DECLARATIONS,
            **capabilities.KNOWN_EXISTING_DECLARATIONS,
        }.items()
        # A reviewed retirement (DECLARED_RETIREMENTS) makes its row terminal on load.
        if "downstream_consumer" in declaration and cid not in capabilities.DECLARED_RETIREMENTS
    }
    expected = sorted(
        cid
        for cid, declaration in declarations.items()
        if declaration.get("consumer_missing") is True
    )
    assert "docs-drift-fix-agent" in expected
    ledger = {cid: capabilities._blank_capability(cid) for cid in declarations}
    for cap in ledger.values():
        # Exercise replacement of stale text and stale missing flags through the report's loader.
        cap.update(status="active", downstream_consumer="old consumer prose", consumer_missing=True)
        cap["event_history"] = [{"type": "migrated", "timestamp": 1}]
    # Terminal rows remain in the ledger after sync, but cannot inflate the live M1 count.
    # Include both reviewed absence and unreviewed prose among that historical debt.
    for status, reviewed in (("retired", True), ("superseded", False)):
        cid = f"issue599-{status}"
        cap = capabilities._blank_capability(cid)
        cap.update(status=status, downstream_consumer="historical consumer prose")
        if reviewed:
            cap["consumer_missing"] = True
        ledger[cid] = cap
    path = tmp_path / "capabilities.json"
    path.write_text(
        json.dumps({"schema_version": capabilities.SCHEMA_VERSION, "capabilities": ledger})
    )
    before = path.read_bytes()
    with (
        patch.object(admission, "_capability_heartbeat"),
        patch(
            "capability_activation_audit.heartbeat_reachable", return_value={"status": "no_caller"}
        ),
        patch.object(
            admission,
            "commitments",
            return_value={"clean": True, "dangling_citations": [], "overdue_without_record": []},
        ),
    ):
        report = admission.report(path=path, ctx={"audit_rows": {}, "fixtures": set()})
    consumers = report["consumers"]
    assert consumers["total"] == len(declarations)
    assert consumers["by_class"]["prose"] == []
    assert consumers["by_class"]["unresolved"] == []
    assert consumers["by_class"]["undeclared"] == []
    assert consumers["by_class"]["consumer_missing"] == expected
    assert consumers["reviewed_absences"] == {
        cid: declarations[cid]["notes"].strip() for cid in expected
    }
    assert consumers["drainable"] == expected
    assert not consumers["drained"]
    assert report["consumer_sync"] == {
        "live_rows": len(declarations),
        "pending": {
            cid: (
                ["downstream_consumer"]
                if cid in expected
                else ["downstream_consumer", "consumer_missing"]
            )
            for cid in sorted(declarations)
        },
    }
    verdicts = {row["capability_id"]: row for row in report["rows"]}
    assert all(not verdicts[cid]["checks"]["consumer_acts"]["ok"] for cid in expected)
    rendered = admission.format_report(report)
    assert f"prose 0, missing {len(expected)}, undeclared 0 — DRAINABLE {len(expected)}" in rendered
    assert (
        f"CONSUMER SYNC: {len(declarations)} of {len(declarations)} live rows pending; "
        "CONSUMERS uses reconciled declarations"
    ) in rendered
    assert "PENDING SYNC route-weights-export: downstream_consumer, consumer_missing" in rendered
    assert "PENDING SYNC docs-drift-fix-agent: downstream_consumer" in rendered
    assert [line.strip() for line in rendered.splitlines() if "REVIEWED ABSENT" in line] == [
        f"REVIEWED ABSENT {cid}: {declarations[cid]['notes'].strip()}" for cid in expected
    ]
    assert {row["capability_id"] for row in report["rows"]} == set(declarations)
    assert "issue599-retired" not in rendered
    assert "issue599-superseded" not in rendered
    assert path.read_bytes() == before

    # Exercise the supported post-sync commands against the same populated ledger. Keep
    # unrelated runtime probes isolated while retaining main's real loader and formatter.
    with (
        patch.object(capabilities, "REG", path),
        patch.object(admission, "_context", return_value={"audit_rows": {}, "fixtures": set()}),
        patch.object(admission, "_capability_heartbeat"),
        patch(
            "capability_activation_audit.heartbeat_reachable", return_value={"status": "no_caller"}
        ),
        patch.object(admission, "commitments", return_value=report["commitments"]),
    ):
        outputs = {}
        for args in ((), ("--json",)):
            output = io.StringIO()
            with patch.object(sys, "argv", ["capability_admission.py", *args]):
                with redirect_stdout(output):
                    assert admission.main() == 0
            outputs[args] = output.getvalue()
        cli_report = json.loads(outputs[("--json",)])
        assert cli_report["consumers"] == consumers
        assert {row["capability_id"] for row in cli_report["rows"]} == set(declarations)
        assert outputs[()] == admission.format_report(cli_report)
        assert path.read_bytes() == before

    # Installing a real consumer drains declaration debt, but cannot stand in for measured acts.
    # Exercise that transition through the same loader and report used for the live-ledger count.
    cid = "docs-drift-fix-agent"
    ledger[cid]["event_history"].append({"type": "invocation", "timestamp": 1})
    path.write_text(
        json.dumps({"schema_version": capabilities.SCHEMA_VERSION, "capabilities": ledger})
    )
    before = path.read_bytes()
    replacement = {
        **capabilities.KNOWN_DECLARATIONS[cid],
        "downstream_consumer": "merge_guard.py:evaluate_merge_gate",
        "notes": "Test a replacement consumer without declaring that it has acted.",
    }
    replacement.pop("consumer_missing")
    # A selectable capability needs measured acts; exercise-bound rails use their own proof.
    replacement.pop("findability_category")
    with (
        patch.dict(capabilities.KNOWN_DECLARATIONS, {cid: replacement}),
        patch.object(admission, "_capability_heartbeat"),
        patch(
            "capability_activation_audit.heartbeat_reachable", return_value={"status": "no_caller"}
        ),
        patch.object(
            admission,
            "commitments",
            return_value={"clean": True, "dangling_citations": [], "overdue_without_record": []},
        ),
    ):
        repaired = admission.report(
            path=path,
            ctx={
                "audit_rows": {},
                "fixtures": set(),
                "acted_on": {cid: 0},
                "now": admission.CONSUMER_ACTS_ENFORCED_FROM + 86400,
            },
        )
    remaining = [name for name in expected if name != cid]
    consumers = repaired["consumers"]
    assert consumers["total"] == len(declarations)
    assert consumers["by_class"]["consumer_missing"] == remaining
    assert consumers["reviewed_absences"] == {
        name: declarations[name]["notes"].strip() for name in remaining
    }
    assert consumers["drainable"] == remaining
    assert consumers["by_class"]["prose"] == []
    assert consumers["by_class"]["unresolved"] == []
    assert consumers["by_class"]["undeclared"] == []
    assert consumers["by_class"]["not_acting"] == [cid]
    assert cid not in consumers["by_class"]["acting"]
    assert not consumers["drained"]
    verdict = next(row for row in repaired["rows"] if row["capability_id"] == cid)
    assert not verdict["checks"]["consumer_acts"]["ok"]
    rendered = admission.format_report(repaired)
    assert (
        f"prose 0, missing {len(remaining)}, undeclared 0 — DRAINABLE {len(remaining)}" in rendered
    )
    assert f"REVIEWED ABSENT {cid}" not in rendered
    assert f"NOT ACTING (trailing window) {cid}" in rendered
    assert path.read_bytes() == before


def test_selftest_ledger_accepts_an_absent_ledger(tmp_path):
    # CI's flat exec-mirror shape before any writing load: no file, so nothing to judge.
    assert admission._selftest_ledger(tmp_path / "capabilities.json") == {}


def test_selftest_ledger_refuses_a_present_ledger_with_no_rows(tmp_path):
    path = tmp_path / "capabilities.json"
    path.write_text(json.dumps({"schema_version": capabilities.SCHEMA_VERSION, "capabilities": {}}))
    try:
        admission._selftest_ledger(path)
    except AssertionError as exc:
        assert "exists but loaded no rows" in str(exc)
    else:
        raise AssertionError("a ledger file that loads no rows must fail the selftest")


def test_the_selftest_reads_the_ledger_through_that_helper():
    src = inspect.getsource(admission._selftest)
    assert src.count("_selftest_ledger(" + "capabilities.REG)") == 1


if __name__ == "__main__":
    raise SystemExit(main())
