"""Isolated offload copies are discarded where nobody reads them and pruned by age elsewhere.

2026-12-12: OFFLOAD_DIR held 79 GB in 1,471 copies, none ever deleted; 1,279 were the role-adjudicator
trials' copies of disposable exact-head worktrees. See dispatcher's "ISOLATED COPIES ARE KEPT ONLY
WHERE SOMEBODY READS THEM"."""

from __future__ import annotations

import os
import time

import pytest

import dispatcher
import review_loop

HOUR = 3600.0


@pytest.fixture
def offloads(tmp_path, monkeypatch):
    root = tmp_path / "offloads"
    monkeypatch.setattr(dispatcher, "OFFLOAD_DIR", root)
    monkeypatch.setattr(dispatcher, "_offload_copies_in_use", lambda: {})
    return root


@pytest.fixture
def workspace(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("print(1)\n")
    return src


def _copy(root, name, age_hours, now):
    child = root / name
    child.mkdir(parents=True)
    (child / "f").write_text("x")
    stamp = now - age_hours * HOUR
    os.utime(child, (stamp, stamp))
    return child


def _name(now, age_hours, tail):
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now - age_hours * HOUR)) + "-" + tail


def test_copy_made_inside_the_context_is_removed_on_exit(offloads, workspace):
    with dispatcher.discarding_isolated_copies() as made:
        copy = dispatcher._isolate_offload_cwd(workspace)
        assert (copy / "a.py").read_text() == "print(1)\n"
    assert made and not copy.exists()
    assert workspace.exists(), "the source is never touched"


def test_copy_is_removed_when_the_block_raises(offloads, workspace):
    with pytest.raises(RuntimeError, match="agent failed"):
        with dispatcher.discarding_isolated_copies():
            copy = dispatcher._isolate_offload_cwd(workspace)
            raise RuntimeError("agent failed")
    assert not copy.exists()


def test_copy_outside_the_context_is_kept_for_the_caller(offloads, workspace):
    """isolate=True still means 'keep it for me to integrate' for every other caller."""
    copy = dispatcher._isolate_offload_cwd(workspace)
    assert copy.exists()


def test_a_held_copy_is_not_discarded(offloads, workspace, monkeypatch, capsys):
    with dispatcher.discarding_isolated_copies():
        copy = dispatcher._isolate_offload_cwd(workspace)
        monkeypatch.setattr(dispatcher, "_offload_copies_in_use", lambda: {copy.name: {"4242"}})
    assert copy.exists()
    assert "held by live process" in capsys.readouterr().err


def test_a_blind_holder_scan_keeps_the_copy(offloads, workspace, monkeypatch, capsys):
    def blind():
        raise RuntimeError("lsof cannot see this process")

    with dispatcher.discarding_isolated_copies():
        copy = dispatcher._isolate_offload_cwd(workspace)
        monkeypatch.setattr(dispatcher, "_offload_copies_in_use", blind)
    assert copy.exists()
    assert "live-holder check unavailable" in capsys.readouterr().err


def test_discard_never_removes_outside_offload_dir(offloads, tmp_path):
    outside = tmp_path / "keep"
    outside.mkdir()
    assert "not a copy under" in dispatcher._remove_offload_copy(outside)
    assert outside.exists()


def test_review_loop_discards_its_reviewer_copy(offloads, workspace, monkeypatch):
    seen = []

    def offload(_reviewer, _prompt, **kw):
        assert kw["isolate"] is True
        seen.append(dispatcher._isolate_offload_cwd(workspace))
        return {"exit": 0, "output": "{}"}

    monkeypatch.setattr(dispatcher, "offload", offload)
    review_loop.dispatcher_offload("codex", "review", "owner/repo#1")
    assert seen and not seen[0].exists()


def test_prune_removes_only_expired_unheld_copies(offloads, monkeypatch):
    now = time.time()
    old = _copy(offloads, _name(now, 100, "old-1"), 100, now)
    held = _copy(offloads, _name(now, 100, "held-2"), 100, now)
    young = _copy(offloads, _name(now, 5, "young-3"), 5, now)
    (offloads / ".retention-note").write_text("hidden files are never copies")
    report = dispatcher.prune_offload_copies(
        retention_hours=72, now=now, holders=lambda: {held.name: {"99"}}
    )
    assert not old.exists() and held.exists() and young.exists()
    assert (offloads / ".retention-note").exists()
    assert (report["copies"], report["expired"], report["removed"], report["held"]) == (3, 2, 1, 1)
    assert report["young"] == 1
    line = dispatcher.format_offload_retention(report)
    assert "held 1 (drainable when the holder exits)" in line and "young 1" in line
    assert "1 expired copies remain" in line


def test_age_is_the_later_of_name_stamp_and_mtime(offloads):
    now = time.time()
    # Named 100 h ago but touched 1 h ago: still in use by someone integrating it.
    touched = _copy(offloads, _name(now, 100, "touched-1"), 1, now)
    report = dispatcher.prune_offload_copies(retention_hours=72, now=now)
    assert touched.exists() and report["expired"] == 0


def test_a_fresh_name_stamp_keeps_a_copy_whose_mtime_was_inherited(offloads):
    """copytree preserves the source directory's mtime, so a new copy can carry an old one."""
    now = time.time()
    fresh = _copy(offloads, _name(now, 1, "fresh-1"), 100, now)
    report = dispatcher.prune_offload_copies(retention_hours=72, now=now)
    assert fresh.exists() and report["expired"] == 0


def test_prune_prints_fully_drained_at_zero(offloads):
    """Latched-gate Q4: the drained state is reachable and distinct from 'not measured'."""
    now = time.time()
    _copy(offloads, _name(now, 100, "old-1"), 100, now)
    report = dispatcher.prune_offload_copies(retention_hours=72, now=now)
    assert report["removed"] == 1
    assert dispatcher.format_offload_retention(report).endswith("fully drained")
    empty = dispatcher.prune_offload_copies(retention_hours=72, now=now)
    assert (empty["copies"], empty["expired"]) == (0, 0)
    assert dispatcher.format_offload_retention(empty).endswith("fully drained")


def test_blind_scan_removes_nothing_and_says_so(offloads):
    now = time.time()
    old = _copy(offloads, _name(now, 100, "old-1"), 100, now)

    def blind():
        raise RuntimeError("ps exited 1")

    report = dispatcher.prune_offload_copies(retention_hours=72, now=now, holders=blind)
    assert old.exists() and report["removed"] == 0
    line = dispatcher.format_offload_retention(report)
    assert "NOT MEASURED" in line and "fully drained" not in line


def test_dry_run_removes_nothing(offloads):
    now = time.time()
    old = _copy(offloads, _name(now, 100, "old-1"), 100, now)
    report = dispatcher.prune_offload_copies(retention_hours=72, now=now, dry_run=True)
    assert old.exists() and report["removed"] == 0
    assert "dry run, 1 removable" in dispatcher.format_offload_retention(report)


@pytest.mark.parametrize(
    ("raw", "hours"),
    [
        ("", 72.0),
        ("24", 24.0),
        ("0", None),
        ("off", None),
        ("junk", 72.0),
        ("nan", 72.0),
        ("inf", 72.0),
        ("-inf", 72.0),
    ],
)
def test_retention_env_and_kill_switch(raw, hours):
    assert dispatcher.offload_retention_hours({dispatcher.OFFLOAD_RETENTION_ENV: raw}) == hours


def test_switched_off_retention_reports_itself(offloads):
    now = time.time()
    old = _copy(offloads, _name(now, 100, "old-1"), 100, now)
    report = dispatcher.prune_offload_copies(retention_hours=None, now=now)
    assert old.exists()
    assert "retention switched off" in dispatcher.format_offload_retention(report)


def test_holder_scan_maps_cwd_and_argv_to_copy_names(tmp_path, monkeypatch):
    offloads = tmp_path / "offloads"
    monkeypatch.setattr(dispatcher, "OFFLOAD_DIR", offloads)
    (offloads / "copy-a" / "sub").mkdir(parents=True)
    me = str(os.getpid())

    class Done:
        def __init__(self, out):
            self.returncode, self.stdout, self.stderr = 0, out, ""

    def run(args, **_kw):
        if args[0] == "lsof":
            return Done(f"p{me}\nn/\np77\nn{offloads}/copy-a/sub\n")
        return Done(f"{me} python3 x\n88 codex --cd {offloads}/copy-b/x\n")

    def lsof_blind(args, **_kw):
        return Done("p1\nn/\n" if args[0] == "lsof" else f"{me} python3 x\n")

    def ps_blind(args, **_kw):
        return Done(f"p{me}\nn/\n" if args[0] == "lsof" else "1 launchd\n")

    monkeypatch.setattr(dispatcher.subprocess, "run", run)
    assert dispatcher._offload_copies_in_use() == {"copy-a": {"77"}, "copy-b": {"88"}}
    # A listing that cannot see this process is blind, never "nothing is held".
    for blind, tool in ((lsof_blind, "lsof"), (ps_blind, "ps")):
        monkeypatch.setattr(dispatcher.subprocess, "run", blind)
        with pytest.raises(RuntimeError, match=f"^{tool} cannot see this process"):
            dispatcher._offload_copies_in_use()


def test_cli_prune_reports_one_line(offloads, capsys):
    assert dispatcher.main(["prune-offloads", "--dry-run"]) == 0
    assert capsys.readouterr().out.startswith("offload retention (72.0h): 0 copies")
