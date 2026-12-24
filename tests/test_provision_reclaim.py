"""Offline git witnesses for #718; all checkouts and event history are disposable."""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import provision

TARGET = "example/repo#718"
OPENER_BRANCH = "orchestrator/issue-718"


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def layout(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "--initial-branch=main", str(origin))
    repos = tmp_path / "repos"
    repos.mkdir()
    canon = repos / provision.repo_slug("example/repo")
    git(tmp_path, "clone", str(origin), str(canon))
    git(canon, "config", "user.email", "test@example.com")
    git(canon, "config", "user.name", "Provision Test")
    git(canon, "commit", "--allow-empty", "-m", "base")
    git(canon, "push", "-u", "origin", "main")
    git(canon, "branch", "pr-head")
    git(canon, "push", "origin", "pr-head")
    monkeypatch.setattr(provision, "REPOS_DIR", repos)
    monkeypatch.setattr(provision, "WORKTREES_DIR", tmp_path / "worktrees")
    monkeypatch.setattr(provision, "base_branch", lambda repo: "main")
    monkeypatch.setattr(provision, "_pr_head_branch", lambda repo, num: "pr-head")
    monkeypatch.delenv("ORCH_ALLOW_STALE_WORKTREE_REUSE", raising=False)
    return canon, tmp_path / "holder [old]+ round"


def hold(layout, branch="pr-head"):
    canon, holder = layout
    git(canon, "worktree", "add", str(holder), branch)
    return holder


def events():
    return [json.loads(line) for line in provision.PROVISION_EVENTS_PATH.read_text().splitlines()]


@pytest.mark.parametrize("lane", ["closer", "opener"])
def test_a_clean_idle_holder_is_reclaimed(layout, lane, capsys, monkeypatch):
    canon, _ = layout
    branch = "pr-head" if lane == "closer" else OPENER_BRANCH
    if lane == "opener":
        git(canon, "branch", branch)
    holder = hold(layout, branch)
    checked_holders = []

    def prove_idle(candidate):
        # Keep this offline positive-path fixture deterministic across restricted hosts.
        # Probe parsing and fail-closed behavior are exercised by the tests below.
        checked_holders.append(candidate)
        return set()

    monkeypatch.setattr(provision, "_live_holder_pids", prove_idle)
    try:
        wt = provision.provision(TARGET, lane)
    except subprocess.CalledProcessError as exc:
        print(exc.stderr)  # Keep git's holder path visible in the deliberate-break receipt.
        raise
    assert (wt / ".git").is_file()
    assert git(wt, "branch", "--show-current") == branch
    assert not holder.exists()
    assert checked_holders == [holder]
    assert (
        f"provision: reclaimed stale worktree {holder} holding {branch}" in capsys.readouterr().out
    )
    rows = events()
    assert len(rows) == 1
    assert rows[0] == {
        "ts": rows[0]["ts"],
        "target": TARGET,
        "lane": lane,
        "outcome": "reclaimed",
        "cause": "branch-held",
        "holder_path": str(holder),
    }
    assert git(canon, "ls-remote", "--heads", "origin", "pr-head")


def test_reclaim_keeps_commits_that_were_never_pushed(layout, monkeypatch, capsys):
    """Deliberate-break receipt (#2013): drop the rev-list preservation block in
    ``_reclaim_branch_holder`` and this test fails (KeyError: preserved_branch)."""
    canon, _ = layout
    holder = hold(layout)
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    git(
        holder,
        "-c",
        "user.name=a",
        "-c",
        "user.email=a@b",
        "commit",
        "--allow-empty",
        "-m",
        "never pushed",
    )
    commit = git(holder, "rev-parse", "HEAD")
    wt = provision.provision(TARGET, "closer")
    assert not holder.exists() and wt.exists()
    last = events()[-1]
    assert last["outcome"] == "reclaimed"
    assert last["preserved_branch"].startswith("preserved/")
    assert last["preserved_commit_count"] == 1
    assert git(canon, "rev-parse", last["preserved_branch"]) == commit
    assert git(wt, "rev-parse", "HEAD") == git(canon, "rev-parse", "origin/pr-head")
    assert "provision: preserved 1 unpushed commit(s) from pr-head" in capsys.readouterr().out


def test_reclaim_without_unpushed_commits_creates_no_branch(layout, monkeypatch):
    canon, _ = layout
    holder = hold(layout)
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    before = git(canon, "for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines()
    provision.provision(TARGET, "closer")
    assert not holder.exists()
    assert "preserved_branch" not in events()[-1]
    after = git(canon, "for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines()
    assert [b for b in after if b.startswith("preserved/")] == [
        b for b in before if b.startswith("preserved/")
    ]


def test_reclaim_preserves_unpushed_when_tag_shares_branch_name(layout, monkeypatch):
    canon, _ = layout
    holder = hold(layout)
    git(canon, "tag", "pr-head", "origin/pr-head")
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    git(
        holder,
        "-c",
        "user.name=a",
        "-c",
        "user.email=a@b",
        "commit",
        "--allow-empty",
        "-m",
        "never pushed",
    )
    commit = git(holder, "rev-parse", "HEAD")
    wt = provision.provision(TARGET, "closer")
    assert not holder.exists() and wt.exists()
    last = events()[-1]
    assert last["outcome"] == "reclaimed"
    assert last["preserved_commit_count"] == 1
    assert git(canon, "rev-parse", last["preserved_branch"]) == commit


def test_reclaim_preserved_branch_name_collision_uses_increment(layout, monkeypatch):
    canon, _ = layout
    frozen = "20260101T000000Z"
    base = f"preserved/{provision.worktree_name(TARGET, 'closer')}-{frozen}"
    real_strftime = time.strftime

    def freeze_stamp(fmt, t=None):
        if fmt == "%Y%m%dT%H%M%SZ":
            return frozen
        return real_strftime(fmt, t)

    monkeypatch.setattr(time, "strftime", freeze_stamp)
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    git(canon, "branch", base, "origin/pr-head")

    def reclaim_once():
        holder = hold(layout)
        git(
            holder,
            "-c",
            "user.name=a",
            "-c",
            "user.email=a@b",
            "commit",
            "--allow-empty",
            "-m",
            "never pushed",
        )
        commit = git(holder, "rev-parse", "HEAD")
        wt = provision.provision(TARGET, "closer")
        assert not holder.exists() and wt.exists()
        git(canon, "worktree", "remove", "--force", str(wt))
        git(canon, "worktree", "prune")
        return commit, events()[-1]

    commit1, first = reclaim_once()
    assert first["preserved_branch"] == f"{base}-1"
    assert git(canon, "rev-parse", first["preserved_branch"]) == commit1

    commit2, second = reclaim_once()
    assert second["preserved_branch"] == f"{base}-2"
    assert git(canon, "rev-parse", second["preserved_branch"]) == commit2


def test_reclaim_rev_list_failure_raises_naming_holder(layout, monkeypatch):
    holder = hold(layout)
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    run = provision._run

    def probe(args, **kwargs):
        if args[:1] == ["git"] and "rev-list" in args and "--not" in args:
            return subprocess.CompletedProcess(args, 128, "", "rev-list inspection denied")
        return run(args, **kwargs)

    monkeypatch.setattr(provision, "_run", probe)
    with pytest.raises(RuntimeError, match="cannot inspect holder") as caught:
        provision.provision(TARGET, "closer")
    assert str(holder) in str(caught.value)
    assert holder.exists()
    assert events()[-1]["outcome"] == "failed"
    assert events()[-1]["cause"] == "branch-held"


@pytest.mark.parametrize("lane", ["closer", "opener"])
def test_b_dirty_holder_is_refused(layout, lane, monkeypatch):
    canon, _ = layout
    monkeypatch.delenv("ORCH_PRESERVE_IDLE_DIRTY_HOLDER", raising=False)
    monkeypatch.setenv("HANDOFF_DIR", str(canon.parent / "private-handoff"))
    branch = "pr-head" if lane == "closer" else OPENER_BRANCH
    if lane == "opener":
        git(canon, "branch", branch)
    holder = hold(layout, branch)
    dirty = holder / "nested" / "keep.txt"
    dirty.parent.mkdir()
    dirty.write_text("uncommitted work")
    (holder / ".gitignore").write_text("ignored.txt\n")
    (holder / "ignored.txt").write_text("ignored work must remain")
    (holder / "staged.txt").write_text("staged work must remain")
    git(holder, "add", "staged.txt")
    with pytest.raises(RuntimeError) as caught:
        provision.provision(TARGET, lane)
    assert str(holder) in str(caught.value)
    assert "nested/keep.txt" in str(caught.value)
    assert dirty.read_text() == "uncommitted work"
    assert len(events()) == 1
    assert events()[0]["outcome"] == "failed"
    assert events()[0]["cause"] == "branch-held"
    if lane == "closer":
        original_head = git(holder, "rev-parse", "HEAD")
        original_status = git(holder, "status", "--porcelain")
        index = Path(git(holder, "rev-parse", "--git-path", "index"))
        index_bytes = index.read_bytes()
        monkeypatch.setenv("ORCH_PRESERVE_IDLE_DIRTY_HOLDER", "1")
        import claims

        assert claims.claim(TARGET, "original-owner", pid=99999999)
        with pytest.raises(RuntimeError, match="native holder claim"):
            provision.provision(TARGET, lane)
        assert dirty.read_text() == "uncommitted work"
        assert claims.release(TARGET, "original-owner")

        def blind(_holder):
            raise provision.ProbeBlindError("cannot establish idle holder")

        monkeypatch.setattr(provision, "_live_holder_pids", blind)
        with pytest.raises(provision.ProbeBlindError):
            provision.provision(TARGET, lane)
        assert git(holder, "branch", "--show-current") == branch
        monkeypatch.setattr(provision, "_live_holder_pids", lambda _holder: set())
        wt = provision.provision(TARGET, lane)
        assert dirty.read_text() == "uncommitted work"
        assert (holder / "ignored.txt").read_text() == "ignored work must remain"
        assert (holder / "staged.txt").read_text() == "staged work must remain"
        assert index.read_bytes() == index_bytes
        assert git(holder, "rev-parse", "HEAD") == original_head
        assert git(holder, "status", "--porcelain") == original_status
        preserved = events()[-1]["preserved_branch"]
        assert git(holder, "branch", "--show-current") == preserved
        assert git(wt, "branch", "--show-current") == branch
        assert git(wt, "status", "--porcelain") == ""
        assert events()[-1]["cause"] == "dirty-holder-preserved"


def test_c_live_holder_is_refused_naming_pid(layout, monkeypatch):
    holder = hold(layout)
    (holder / "dirty.txt").write_text("preserve this live work")
    monkeypatch.setenv("ORCH_PRESERVE_IDLE_DIRTY_HOLDER", "1")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)", str(holder)],
        cwd=layout[0].parent,
        start_new_session=True,
    )
    try:
        with pytest.raises(RuntimeError) as caught:
            provision.provision(TARGET, "closer")
        assert str(holder) in str(caught.value)
        if isinstance(caught.value, provision.ProbeBlindError):
            assert "process listing cannot see this process" in str(caught.value)
            assert events()[0]["cause"] == "probe-blind"
        elif "cannot check live processes" in str(caught.value):
            # Restricted hosts may reject enumeration before the live PID is visible.
            # Refusal is safe here; deterministic PID detection is covered below.
            assert events()[0]["outcome"] == "failed"
        else:
            assert str(proc.pid) in str(caught.value)
        assert holder.exists()
        assert proc.poll() is None
        assert len(events()) == 1
        assert events()[0]["cause"] in {"branch-held", "probe-blind"}
        assert events()[0]["outcome"] == "failed"
    finally:
        # Kill and reap the entire disposable process group.
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


@pytest.mark.parametrize("ahead", [False, True])
def test_d_existing_opener_branch_preserves_commits(layout, ahead):
    canon, _ = layout
    git(canon, "switch", "-c", OPENER_BRANCH)
    if ahead:
        git(canon, "commit", "--allow-empty", "-m", "keep me")
    tip = git(canon, "rev-parse", "HEAD")
    git(canon, "switch", "main")
    wt = provision.provision(TARGET, "opener")
    assert git(wt, "rev-parse", "HEAD") == tip
    assert git(wt, "branch", "--show-current") == OPENER_BRANCH
    assert len(events()) == 1
    assert events()[0]["outcome"] == "reused"
    assert events()[0]["cause"] == "branch-exists"


def test_e_empty_and_missing_ledger_are_distinct(capsys):
    assert provision.main(["--report", "--days", "7"]) == 0
    missing = capsys.readouterr().out
    assert "unmeasured: no ledger" in missing
    assert "= 0 over 7d" not in missing
    assert "provision: failed(branch-held|branch-exists) = " in missing
    provision.PROVISION_EVENTS_PATH.touch()
    assert provision.main(["--report", "--days", "7"]) == 0
    empty = capsys.readouterr().out
    assert "provision: failed(branch-held|branch-exists) = 0 over 7d" in empty
    assert "unmeasured" not in empty
    assert "provision: malformed_lines=0" in empty


@pytest.mark.parametrize("nested", [False, True])
def test_f_cwd_only_live_holder_is_refused_naming_pid(layout, nested):
    holder = hold(layout)
    cwd = holder
    if nested:
        # Git ignores empty directories, so the holder remains clean.
        cwd = holder / "nested"
        cwd.mkdir()
    proc = subprocess.Popen(["sleep", "300"], cwd=cwd, start_new_session=True)
    try:
        with pytest.raises(RuntimeError) as caught:
            provision.provision(TARGET, "closer")
        assert str(proc.pid) in str(caught.value)
        assert "live pid" in str(caught.value)
        assert holder.exists()
        assert proc.poll() is None
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


@pytest.mark.parametrize("lsof_mode", ["available", "no-matches", "missing"])
def test_g_symlink_alias_in_argv_is_refused(layout, tmp_path, monkeypatch, lsof_mode):
    # procps honors COLUMNS even with stdout captured; full argv must survive.
    monkeypatch.setenv("COLUMNS", "80")
    run = provision._run

    def probe(args, **kwargs):
        if args[0] == "lsof" and lsof_mode == "missing":
            raise FileNotFoundError("lsof missing")
        if args[0] == "lsof" and lsof_mode == "no-matches":
            return subprocess.CompletedProcess(args, 1, "", "")
        return run(args, **kwargs)

    monkeypatch.setattr(provision, "_run", probe)
    holder = hold(layout)
    alias = tmp_path / "alias"
    alias.symlink_to(holder, target_is_directory=True)
    # Python retains the alias argument without using it as cwd.
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)", str(alias)],
        cwd=tmp_path,
        start_new_session=True,
    )
    try:
        with pytest.raises(RuntimeError) as caught:
            provision.provision(TARGET, "closer")
        if lsof_mode == "missing":
            # Losing cwd inspection must still refuse, even if argv could be scanned.
            assert "cannot check live processes" in str(caught.value)
            assert "lsof missing" in str(caught.value)
        elif isinstance(caught.value, provision.ProbeBlindError):
            assert "process listing cannot see this process" in str(caught.value)
            assert events()[0]["cause"] == "probe-blind"
        elif "cannot check live processes" in str(caught.value):
            # An unavailable process-list service must refuse rather than reclaim.
            assert events()[0]["outcome"] == "failed"
        else:
            assert str(proc.pid) in str(caught.value)
            assert "live pid" in str(caught.value)
        assert holder.exists()
        assert proc.poll() is None
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


def test_missing_holder_directory_is_pruned(layout):
    holder = hold(layout)
    shutil.rmtree(holder)
    wt = provision.provision(TARGET, "closer")
    assert (wt / ".git").exists()
    assert str(holder) not in git(layout[0], "worktree", "list", "--porcelain")
    assert events()[0]["outcome"] == "ok"


@pytest.mark.parametrize("unique", [False, True])
def test_diverged_opener_resumes_unpublished_work_and_only_resets_remote_backed_work(
    layout, unique
):
    canon, _ = layout
    git(canon, "switch", "-c", OPENER_BRANCH)
    git(canon, "commit", "--allow-empty", "-m", "old work")
    tip = git(canon, "rev-parse", "HEAD")
    if not unique:
        git(canon, "push", "origin", f"{OPENER_BRANCH}:archived-work")
    git(canon, "switch", "main")
    git(canon, "commit", "--allow-empty", "-m", "new base")
    git(canon, "push", "origin", "main")
    if unique:
        wt = provision.provision(TARGET, "opener")
        assert git(canon, "rev-parse", OPENER_BRANCH) == tip
        assert git(wt, "rev-parse", "HEAD") == tip
        assert events()[0]["outcome"] == "reused"
        assert events()[0]["cause"] == "branch-resume"
        assert tip in events()[0]["unpublished_commits"]
        # Unrelated/custom branch ownership remains ambiguous and cannot be
        # reset or adopted under a standard issue's dispatch authority.
        git(canon, "branch", "custom-work", tip)
        with pytest.raises(RuntimeError, match="commits absent from every remote ref"):
            provision.provision("example/repo#719", "opener", branch="custom-work")
        assert git(canon, "rev-parse", "custom-work") == tip
        assert events()[-1]["cause"] == "branch-exists"
        assert events()[-1]["requested_branch"] == "custom-work"
    else:
        wt = provision.provision(TARGET, "opener")
        assert git(wt, "rev-parse", "HEAD") == git(canon, "rev-parse", "origin/main")
        assert git(canon, "rev-parse", "origin/archived-work") == tip
        assert events()[0]["outcome"] == "reclaimed"
        assert events()[0]["cause"] == "branch-reset"


def test_process_probe_failure_refuses_reclaim(layout, monkeypatch):
    holder = hold(layout)
    run = provision._run

    def probe(args, **kwargs):
        if args[0] == "lsof":
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[0] == "pgrep":
            return subprocess.CompletedProcess(args, 2, "", "process inspection denied")
        return run(args, **kwargs)

    monkeypatch.setattr(provision, "_run", probe)
    with pytest.raises(RuntimeError, match="cannot check live processes"):
        provision.provision(TARGET, "closer")
    assert holder.exists()
    assert events()[0]["outcome"] == "failed"


@pytest.mark.parametrize("failure", ["missing", "denied", "error-one"])
def test_lsof_failure_refuses_reclaim(layout, monkeypatch, failure):
    holder = hold(layout)
    run = provision._run

    def probe(args, **kwargs):
        if args[0] == "pgrep":
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[0] == "ps":
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "lsof":
            if failure == "missing":
                raise FileNotFoundError("lsof missing")
            return subprocess.CompletedProcess(
                args, 1 if failure == "error-one" else 2, "", "inspection denied"
            )
        return run(args, **kwargs)

    monkeypatch.setattr(provision, "_run", probe)
    with pytest.raises(RuntimeError, match="cannot check live processes.*lsof"):
        provision.provision(TARGET, "closer")
    assert holder.exists()
    assert events()[0]["outcome"] == "failed"


@pytest.mark.parametrize("nested", [False, True])
def test_cwd_probe_parses_pid_and_resolves_alias(tmp_path, monkeypatch, nested):
    holder = tmp_path / "real"
    holder.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(holder, target_is_directory=True)
    cwd = alias / "nested" if nested else alias
    calls = []

    def probe(args, **kwargs):
        calls.append(args)
        if args[0] == "pgrep":
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[0] == "ps":
            return subprocess.CompletedProcess(args, 0, "", "")
        assert args == ["lsof", "-a", "-d", "cwd", "-Fn"]
        return subprocess.CompletedProcess(
            args, 0, f"p10\nfcwd\nn{holder}-unrelated\np42\nfcwd\nn{cwd}\n", ""
        )

    monkeypatch.setattr(provision, "_run", probe)
    assert provision._live_holder_pids(holder) == {"42"}
    assert sum(args[0] == "lsof" for args in calls) == 1


def test_visible_probes_allow_idle_holder(tmp_path, monkeypatch):
    monkeypatch.setattr(provision, "_pgrep_base", lambda: ["pgrep"])  # fakes match the plain form

    def probe(args, **kwargs):
        if args[0] == "lsof":
            output = f"p{os.getpid()}\nn{Path.cwd()}\n"
        elif args[0] == "ps":
            output = f"{os.getpid()} python -m pytest\n"
        elif args == ["pgrep", "-f", "."]:
            output = f"{os.getpid()}\n"
        else:
            return subprocess.CompletedProcess(args, 1, "", "")
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(provision, "_run", probe)
    assert provision._live_holder_pids(tmp_path) == set()


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("option", [False, True])
def test_argv_probe_resolves_symlink_alias(tmp_path, monkeypatch, nested, option):
    holder = tmp_path / "real"
    holder.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(holder, target_is_directory=True)
    argument = str(alias / "nested" if nested else alias)
    if option:
        argument = "--worktree=" + argument

    def probe(args, **kwargs):
        if args[0] == "lsof":
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[0] == "pgrep":
            return subprocess.CompletedProcess(args, 1, "", "")
        assert args == ["ps", "-axww", "-o", "pid=,command="]
        return subprocess.CompletedProcess(args, 0, f"42 python worker.py {argument}\n", "")

    monkeypatch.setattr(provision, "_run", probe)
    assert provision._live_holder_pids(holder) == {"42"}


def test_live_probe_result_refuses_reclaim(layout, monkeypatch):
    """Exercise the live-PID branch even when the host cannot enumerate processes."""
    monkeypatch.setattr(provision, "_pgrep_base", lambda: ["pgrep"])  # fakes match the plain form
    holder = hold(layout)
    run = provision._run

    def probe(args, **kwargs):
        if args[0] == "lsof":
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[0] == "pgrep":
            assert args == ["pgrep", "-f", re.escape(str(holder))]
            return subprocess.CompletedProcess(args, 0, "12345\n", "")
        if args[0] == "ps":
            return subprocess.CompletedProcess(
                args, 0, f"12345 python worker.py {shlex.quote(str(holder))}\n", ""
            )
        return run(args, **kwargs)

    monkeypatch.setattr(provision, "_run", probe)
    with pytest.raises(RuntimeError) as caught:
        provision.provision(TARGET, "closer")
    assert str(holder) in str(caught.value)
    assert "live pid 12345" in str(caught.value)
    assert holder.exists()
    assert events()[0]["outcome"] == "failed"


def test_fresh_and_existing_worktree_emit_one_event_each(layout, monkeypatch):
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    wt = provision.provision(TARGET, "opener")
    assert provision.provision(TARGET, "opener") == wt
    (wt / "dirty.txt").write_text("keep")
    # owner 2026-11-05: an earlier agent's uncommitted work is preserved and no longer blocks the dispatch
    assert provision.provision(TARGET, "opener") == wt
    monkeypatch.setenv("ORCH_ALLOW_STALE_WORKTREE_REUSE", "1")
    assert provision.provision(TARGET, "opener") == wt
    assert [e["outcome"] for e in events()] == ["ok", "reused", "reused", "reused"]
    assert events()[2]["cause"] == "branch-exists" and events()[2]["preserved_branch"].startswith(
        "preserved/"
    )


def test_behind_only_worktree_is_fast_forwarded_and_reused(layout, tmp_path):
    canon, _ = layout
    wt = provision.provision(TARGET, "closer")
    other = tmp_path / "other"  # the PR's agent pushes from elsewhere
    git(tmp_path, "clone", "--branch", "pr-head", str(tmp_path / "origin.git"), str(other))
    git(
        other,
        "-c",
        "user.name=a",
        "-c",
        "user.email=a@b",
        "commit",
        "--allow-empty",
        "-m",
        "pushed by the PR's agent",
    )
    git(other, "push", "origin", "pr-head")
    tip = git(other, "rev-parse", "HEAD")
    assert provision.provision(TARGET, "closer") == wt
    assert git(wt, "rev-parse", "HEAD") == tip
    assert events()[-1]["outcome"] == "reused" and events()[-1]["cause"] == "fast-forwarded"


@pytest.mark.parametrize("state", ["ahead", "dirty"])
def test_stale_worktree_work_is_preserved_then_provisioned_fresh(layout, monkeypatch, state):
    canon, _ = layout
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    wt = provision.provision(TARGET, "closer")
    if state == "ahead":
        git(
            wt,
            "-c",
            "user.name=a",
            "-c",
            "user.email=a@b",
            "commit",
            "--allow-empty",
            "-m",
            "unpushed work",
        )
    else:
        (wt / "partial.py").write_text("work in progress\n")
    work = git(wt, "rev-parse", "HEAD")
    assert provision.provision(TARGET, "closer") == wt  # no refusal: provisioned fresh
    preserved = events()[-1]["preserved_branch"]
    assert git(wt, "rev-parse", "HEAD") == git(canon, "rev-parse", "origin/pr-head")
    kept = git(canon, "rev-parse", preserved)
    if state == "ahead":
        assert kept == work  # the unpushed commit is kept
    else:
        assert "partial.py" in git(canon, "show", "--name-only", "--format=", kept)
    assert not (wt / "partial.py").exists()


def test_live_process_in_a_stale_worktree_still_refuses_and_says_it_drains(layout, monkeypatch):
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: {"4242"})
    wt = provision.provision(TARGET, "closer")
    (wt / "partial.py").write_text("agent still writing\n")
    with pytest.raises(RuntimeError, match="live pid 4242.*drainable 1"):
        provision.provision(TARGET, "closer")
    assert (wt / "partial.py").exists()


@pytest.mark.parametrize("lane", ["closer", "opener"])
def test_failed_fetch_preserves_cached_ref_provisioning(layout, monkeypatch, lane):
    run = provision._run

    def fail_fetch(args, **kwargs):
        if "fetch" in args:
            assert kwargs["check"] is False
            return subprocess.CompletedProcess(args, 1, "", "offline")
        return run(args, **kwargs)

    monkeypatch.setattr(provision, "_run", fail_fetch)
    wt = provision.provision(TARGET, lane)
    assert (wt / ".git").is_file()
    assert events()[0]["outcome"] == "ok"


def test_clone_failure_is_recorded(monkeypatch):
    def fail(repo):
        raise RuntimeError("clone failed")

    monkeypatch.setattr(provision, "ensure_canonical", fail)
    with pytest.raises(RuntimeError, match="clone failed"):
        provision.provision(TARGET, "closer")
    assert len(events()) == 1
    assert events()[0]["outcome"] == "failed"
    assert events()[0]["cause"] == "provision-error"


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_interruption_is_recorded_and_reraised(monkeypatch, interruption):
    def interrupt(*args):
        raise interruption()

    monkeypatch.setattr(provision, "_provision", interrupt)
    with pytest.raises(interruption):
        provision.provision(TARGET, "closer")
    assert len(events()) == 1
    assert events()[0]["outcome"] == "failed"
    assert events()[0]["cause"] == "interrupted"


def test_report_skips_torn_line(capsys):
    row = {"ts": datetime.now(timezone.utc).isoformat(), "outcome": "ok", "cause": "new-worktree"}
    provision.PROVISION_EVENTS_PATH.write_text(json.dumps(row) + '\n{"ts":')
    provision.report(7)
    out = capsys.readouterr().out
    assert "provision: malformed_lines=1" in out
    assert "provision: ok = 1" in out


def test_report_counts_only_recent_branch_failures(capsys):
    now = datetime.now(timezone.utc)
    rows = [
        {"ts": (now - timedelta(days=age)).isoformat(), "outcome": outcome, "cause": cause}
        for age, outcome, cause in [
            (1, "failed", "branch-held"),
            (2, "failed", "branch-exists"),
            (3, "failed", "provision-error"),
            (1, "reclaimed", "branch-held"),
            (8, "failed", "branch-held"),
        ]
    ]
    rows.append(
        {
            "ts": (now - timedelta(days=1)).isoformat(),
            "outcome": "reclaimed",
            "cause": "branch-held",
            "preserved_branch": "preserved/example__repo__718__closer-20260101T000000Z",
            "preserved_commit_count": 2,
        }
    )
    provision.PROVISION_EVENTS_PATH.write_text("".join(json.dumps(row) + "\n" for row in rows))
    provision.main(["--report", "--days", "7"])
    out = capsys.readouterr().out
    assert "provision: failed(branch-held|branch-exists) = 2 over 7d" in out
    assert "provision: failed = 3" in out
    assert "provision: reclaimed(branch-held) = 2" in out
    assert "provision: preserved_branches=1" in out


def test_report_cli_honors_temporary_ledger_env():
    result = subprocess.run(
        [sys.executable, str(Path(provision.__file__)), "--report", "--days", "2"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "unmeasured: no ledger" in result.stdout
    assert "over 2d" in result.stdout


@pytest.mark.parametrize("pgrep_match", [False, True])
def test_argv_sibling_prefix_is_not_a_live_holder(tmp_path, monkeypatch, pgrep_match):
    monkeypatch.setattr(provision, "_pgrep_base", lambda: ["pgrep"])  # fakes match the plain form
    holder = tmp_path / "wt__1"
    sibling = tmp_path / "wt__10"

    def probe(args, **kwargs):
        if args[0] == "lsof":
            return subprocess.CompletedProcess(args, 0, f"p{os.getpid()}\nn{Path.cwd()}\n", "")
        if args == ["pgrep", "-f", "."]:
            return subprocess.CompletedProcess(args, 0, f"{os.getpid()}\n", "")
        if args[0] == "pgrep":
            return subprocess.CompletedProcess(
                args, 0 if pgrep_match else 1, "42\n" if pgrep_match else "", ""
            )
        assert args[0] == "ps"
        return subprocess.CompletedProcess(
            args, 0, f"{os.getpid()} python -m pytest\n42 python {sibling}/worker.py\n", ""
        )

    monkeypatch.setattr(provision, "_run", probe)
    assert provision._live_holder_pids(holder) == set()


@pytest.mark.parametrize("blind", ["lsof", "pgrep", "ps"])
def test_blind_probe_refuses_and_records_ledger(layout, monkeypatch, blind):
    holder = hold(layout)
    run = provision._run

    def probe(args, **kwargs):
        if args[0] == "lsof":
            output = f"p{os.getpid()}\nn{Path.cwd()}\n"
        elif args[0] == "ps":
            output = f"{os.getpid()} python -m pytest\n"
        elif args[0] == "pgrep":
            output = f"{os.getpid()}\n" if args[-1] == "." else ""
        else:
            return run(args, **kwargs)
        if args[0] == blind:
            output = ""
        return subprocess.CompletedProcess(args, 0 if output or args[0] == "ps" else 1, output, "")

    monkeypatch.setattr(provision, "_run", probe)
    with pytest.raises(provision.ProbeBlindError) as caught:
        provision.provision(TARGET, "closer")
    assert str(caught.value) == (
        f"cannot verify that no process holds {holder}: "
        f"process listing cannot see this process ({blind})"
    )
    assert holder.exists()
    assert events()[0]["outcome"] == "failed"
    assert events()[0]["cause"] == "probe-blind"


def test_pgrep_includes_ancestors_on_macos(monkeypatch):
    """Without `-a`, BSD pgrep hides the caller and its ancestors, so the self-visibility check
    would declare every probe blind on macOS and no reclaim could ever happen there."""
    prov = provision
    monkeypatch.setattr(prov.sys, "platform", "darwin")
    assert prov._pgrep_base() == ["pgrep", "-a"]
    monkeypatch.setattr(prov.sys, "platform", "linux")
    assert prov._pgrep_base() == ["pgrep"]


def test_worktree_stuck_mid_cherry_pick_is_preserved_without_switching(layout, monkeypatch):
    """2026-11-05 Orchestrator#1129: an agent left a cherry-pick in progress; git refused to switch."""
    canon, _ = layout
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    wt = provision.provision(TARGET, "closer")
    ident = ["-c", "user.name=a", "-c", "user.email=a@b"]
    (wt / "f.txt").write_text("base\n")
    git(wt, "add", "f.txt")
    git(wt, *ident, "commit", "-m", "base f")
    git(wt, "switch", "-c", "side")
    (wt / "f.txt").write_text("side\n")
    git(wt, *ident, "commit", "-am", "side f")
    side = git(wt, "rev-parse", "HEAD")
    git(wt, "switch", "pr-head")
    (wt / "f.txt").write_text("ours\n")
    git(wt, *ident, "commit", "-am", "ours f")
    subprocess.run(["git", "-C", str(wt), *ident, "cherry-pick", side], capture_output=True)
    (wt / "f.txt").write_text("resolved\n")
    git(wt, "add", "f.txt")  # resolution staged, cherry-pick unfinished
    head = git(wt, "rev-parse", "HEAD")
    assert provision.provision(TARGET, "closer") == wt  # no refusal
    event = events()[-1]
    assert event["preserved_without_switch"] is True
    kept = event["preserved_branch"]
    assert git(canon, "rev-parse", f"{kept}^") == head  # the stash commit sits on the agent's HEAD
    assert git(canon, "show", f"{kept}:f.txt") == "resolved"
    assert git(wt, "rev-parse", "HEAD") == git(canon, "rev-parse", "origin/pr-head")


def test_unmerged_index_is_archived_and_provision_drains(layout, monkeypatch):
    canon, _ = layout
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    wt = provision.provision(TARGET, "closer")
    (wt / "conflict.txt").write_text("base\n")
    git(wt, "add", "conflict.txt")
    git(wt, "commit", "-m", "add base")
    git(wt, "switch", "-c", "side")
    (wt / "conflict.txt").write_text("side\n")
    git(wt, "commit", "-am", "change side")
    git(wt, "switch", "pr-head")
    (wt / "conflict.txt").write_text("ours\n")
    git(wt, "commit", "-am", "change ours")
    merge = subprocess.run(["git", "-C", str(wt), "merge", "side"], capture_output=True)
    assert merge.returncode == 1
    assert git(wt, "ls-files", "--unmerged")
    (wt / "notes.txt").write_text("agent notes\n")
    (wt / "staged.txt").write_text("staged work\n")
    git(wt, "add", "staged.txt")
    before_head = git(wt, "rev-parse", "HEAD")
    before_merge = git(wt, "rev-parse", "MERGE_HEAD")
    before_index = git(wt, "ls-files", "--stage")
    before_file = (wt / "conflict.txt").read_bytes()

    assert provision.provision(TARGET, "closer") == wt

    event = events()[-1]
    archived = Path(event["preserved_worktree"])
    assert archived != wt
    assert git(archived, "branch", "--show-current") == event["preserved_branch"]
    assert git(archived, "rev-parse", "HEAD") == before_head
    assert git(archived, "rev-parse", "MERGE_HEAD") == before_merge
    assert git(archived, "ls-files", "--stage") == before_index
    assert (archived / "conflict.txt").read_bytes() == before_file
    assert (archived / "notes.txt").read_text() == "agent notes\n"
    assert (archived / "staged.txt").read_text() == "staged work\n"
    assert git(wt, "branch", "--show-current") == "pr-head"
    assert git(wt, "rev-parse", "HEAD") == git(canon, "rev-parse", "origin/pr-head")
    assert not git(wt, "status", "--porcelain")


@pytest.mark.parametrize("lane", ["closer", "opener"])
def test_native_clean_idle_holder_is_reclaimed(layout, lane, capsys):
    """Unmocked process probes on the dispatcher host; ledger isolated by conftest."""
    canon, _ = layout
    branch = "pr-head" if lane == "closer" else OPENER_BRANCH
    if lane == "opener":
        git(canon, "branch", branch)
    holder = hold(layout, branch)
    wt = provision.provision(TARGET, lane)
    assert (wt / ".git").is_file()
    assert git(wt, "branch", "--show-current") == branch
    assert not holder.exists()
    assert (
        f"provision: reclaimed stale worktree {holder} holding {branch}" in capsys.readouterr().out
    )
    rows = events()
    assert len(rows) == 1
    assert rows[0]["outcome"] == "reclaimed"
    assert rows[0]["cause"] == "branch-held"
    assert rows[0]["holder_path"] == str(holder)


@pytest.mark.parametrize("lane", ["closer", "opener"])
def test_native_reclaim_disabled_exit_128_names_holder(layout, lane, monkeypatch):
    """Disable reclaim, then restore it and reclaim the same holder using native probes."""
    canon, _ = layout
    branch = "pr-head" if lane == "closer" else OPENER_BRANCH
    if lane == "opener":
        git(canon, "branch", branch)
    holder = hold(layout, branch)
    holder_inode = holder.stat().st_ino
    holder_head = git(holder, "rev-parse", "HEAD")
    with monkeypatch.context() as disabled:
        disabled.setattr(provision, "_reclaim_branch_holder", lambda *args, **kwargs: None)
        with pytest.raises(subprocess.CalledProcessError) as caught:
            provision.provision(TARGET, lane)
    assert caught.value.returncode == 128
    assert str(holder) in (caught.value.stderr or "")
    assert holder.stat().st_ino == holder_inode
    assert git(holder, "rev-parse", "HEAD") == holder_head
    assert git(holder, "branch", "--show-current") == branch
    print(f"provision: disabled reclaim: git exit 128: {caught.value.stderr.strip()}")

    wt = provision.provision(TARGET, lane)
    assert not holder.exists()
    assert git(wt, "branch", "--show-current") == branch
    assert git(wt, "rev-parse", "HEAD") == holder_head
    refused, reclaimed = events()
    assert refused["outcome"] == "failed"
    assert reclaimed["outcome"] == "reclaimed"
    assert reclaimed["cause"] == "branch-held"
    assert reclaimed["holder_path"] == str(holder)


@pytest.mark.parametrize(
    "text,seconds",
    [
        ("11:12:09", 40329.0),
        ("02-14:54:07", 2 * 86400 + 53647.0),
        ("0:00.25", 0.25),
        ("05:03", 303.0),
    ],
)
def test_ps_seconds_parses_etime_and_cputime(text, seconds):
    assert provision._ps_seconds(text) == pytest.approx(seconds)


def _child_in(holder):
    return subprocess.Popen(["sleep", "300"], cwd=str(holder))


def _faked_probes(monkeypatch, proc, *, cpu_s):
    monkeypatch.setattr(
        provision, "_live_holder_pids", lambda _h: {str(proc.pid)} if proc.poll() is None else set()
    )
    monkeypatch.setattr(
        provision,
        "_holder_process",
        lambda pid, _h: {
            "pid": pid,
            "ppid": "1",
            "age_s": 40329.0,
            "cpu_s": cpu_s,
            "comm": "unzip",
        },
    )


def test_a_stale_orphan_holding_the_worktree_is_ended_and_the_holder_reclaimed(layout, monkeypatch):
    """2026-11-11: an orphaned `unzip` (11 h, 0.00 s CPU, parent pid 1) made every reclaim of
    stranske__Workflows__4635__opener refuse "live pid" for 36 of 60 closer rounds."""
    holder = hold(layout)
    proc = _child_in(holder)
    try:
        _faked_probes(monkeypatch, proc, cpu_s=0.0)
        wt = provision.provision(TARGET, "closer")
        assert proc.wait(timeout=10) is not None
        assert not holder.exists() and wt.exists()
        ended = [e for e in events() if e.get("stale_orphans_ended")]
        assert ended and ended[-1]["stale_orphans_ended"][0]["pid"] == str(proc.pid)
    finally:
        proc.kill()


def test_a_holder_process_using_cpu_is_never_ended(layout, monkeypatch):
    holder = hold(layout)
    proc = _child_in(holder)
    try:
        _faked_probes(monkeypatch, proc, cpu_s=120.0)
        with pytest.raises(RuntimeError, match=r"live pid \d+ \(stale orphans 0 of 1\)"):
            provision.provision(TARGET, "closer")
        assert proc.poll() is None and holder.exists()
    finally:
        proc.kill()


def test_mismatched_agent_worktree_is_set_aside_with_its_work(layout, monkeypatch):
    """Owner 2026-11-30: a retry on another agent drains the previous agent's worktree instead of
    refusing every round (trip-planner#2082: 250 refusals; Pension-Data#1079 held 1 unpushed commit).
    """
    canon, _ = layout
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    wt = provision.provision(TARGET, "opener", "gemini/issue-718")
    git(
        wt, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "--allow-empty", "-m", "unpushed"
    )
    old_head = git(wt, "rev-parse", "HEAD")
    (wt / "scratch.txt").write_text("uncommitted\n")
    assert provision.provision(TARGET, "opener", "claude/issue-718") == wt
    assert git(wt, "branch", "--show-current") == "claude/issue-718"
    assert git(wt, "rev-parse", "HEAD") == git(canon, "rev-parse", "origin/main")
    last = events()[-1]
    assert last["set_aside_cause"] == "branch-mismatch"
    assert last["cause"] == "new-worktree"
    assert last["previous_branch"] == "gemini/issue-718"
    preserved = last["preserved_branch"]
    assert preserved.startswith("preserved/")
    assert git(canon, "rev-parse", f"{preserved}^") == old_head
    assert git(canon, "show", f"{preserved}:scratch.txt") == "uncommitted"


def test_mismatched_clean_agent_worktree_drains(layout, monkeypatch):
    """The trip-planner#2082 shape: clean, nothing unpushed, on the old agent's branch."""
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    provision.provision(TARGET, "opener", "gemini/issue-718")
    wt = provision.provision(TARGET, "opener", "claude/issue-718")
    assert git(wt, "branch", "--show-current") == "claude/issue-718"
    assert git(wt, "status", "--porcelain") == ""
    assert events()[-1]["set_aside_cause"] == "branch-mismatch"


def test_mismatch_provenance_survives_an_existing_requested_branch(layout, monkeypatch):
    """The requested branch already exists in the canonical repo: `cause` becomes branch-exists and the
    set-aside provenance stays in its own field."""
    canon, _ = layout
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    provision.provision(TARGET, "opener", "gemini/issue-718")
    git(canon, "branch", "claude/issue-718", "origin/main")
    wt = provision.provision(TARGET, "opener", "claude/issue-718")
    assert git(wt, "branch", "--show-current") == "claude/issue-718"
    last = events()[-1]
    assert last["cause"] == "branch-exists"
    assert last["set_aside_cause"] == "branch-mismatch"
    assert last["previous_branch"] == "gemini/issue-718"
    assert last["preserved_branch"].startswith("preserved/")


def test_set_aside_keeps_ignored_outputs_and_drops_caches(layout, monkeypatch):
    """Ignored files are in neither the preserved branch nor a stash; outputs are moved out before the
    forced removal, regenerable caches are not."""
    canon, _ = layout
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    common = Path(git(canon, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    (common / "info").mkdir(exist_ok=True)
    (common / "info" / "exclude").write_text("outputs/\n.pytest_cache/\n")
    wt = provision.provision(TARGET, "opener", "gemini/issue-718")
    (wt / "outputs").mkdir()
    (wt / "outputs" / "result.csv").write_text("a,b\n1,2\n")
    (wt / ".pytest_cache").mkdir()
    (wt / ".pytest_cache" / "v").write_text("cache")
    assert provision.provision(TARGET, "opener", "claude/issue-718") == wt
    last = events()[-1]
    kept = Path(last["ignored_kept_dir"])
    assert last["ignored_kept"] == ["outputs"]
    assert (kept / "outputs" / "result.csv").read_text() == "a,b\n1,2\n"
    assert not (kept / ".pytest_cache").exists()
    assert kept.parent.name == "set-aside" and "ignored_kept_error" not in last


def test_set_aside_folder_prunes_entries_past_retention(layout, monkeypatch):
    """The set-aside folder is drained by the set-aside itself: entries older than SET_ASIDE_KEEP_DAYS go,
    younger ones and today's stay, and the counts are recorded even when nothing is pruned."""
    canon, _ = layout
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    root = provision._set_aside_dir()
    old = root / "example__repo__718__opener-20200101T000000Z"
    young = root / time.strftime("example__repo__1__opener-%Y%m%dT%H%M%SZ", time.gmtime())
    unstamped = root / "hand-placed"
    for entry in (old, young, unstamped):
        (entry / "outputs").mkdir(parents=True)
        (entry / "outputs" / "r.csv").write_text("x")
    stale = time.time() - (provision.SET_ASIDE_KEEP_DAYS + 1) * 86400
    os.utime(unstamped, (stale, stale))
    wt = provision.provision(TARGET, "opener", "gemini/issue-718")
    assert provision.provision(TARGET, "opener", "claude/issue-718") == wt
    last = events()[-1]
    assert last["set_aside_prune"] == {
        "keep_days": provision.SET_ASIDE_KEEP_DAYS,
        "entries": 3,
        "pruned": 2,
        "remaining": 1,
    }
    assert not old.exists() and not unstamped.exists() and young.exists()
    assert "set_aside_prune_error" not in last
    # Fully drained of expired entries: the next prune reports zero pruned, not a missing field.
    again: dict = {}
    provision._prune_set_aside(again)
    assert again["set_aside_prune"]["pruned"] == 0
    assert again["set_aside_prune"]["remaining"] == 1


def test_set_aside_prune_falls_back_to_mtime_on_a_malformed_stamp(layout):
    root = provision._set_aside_dir()
    bad = (
        root / "example__repo__9__opener-20261301T000000Z"
    )  # month 13 matches the pattern, fails to parse
    bad.mkdir(parents=True)
    stale = time.time() - (provision.SET_ASIDE_KEEP_DAYS + 1) * 86400
    os.utime(bad, (stale, stale))
    event: dict = {}
    provision._prune_set_aside(event)
    assert not bad.exists()
    assert event["set_aside_prune"]["pruned"] == 1 and "set_aside_prune_error" not in event


def test_set_aside_prune_failures_are_recorded_and_never_refuse(layout, monkeypatch):
    """A delete that fails, or a folder that cannot be listed, is recorded; the set-aside still completes."""
    canon, _ = layout
    monkeypatch.setattr(provision, "_live_holder_pids", lambda wt: set())
    old = provision._set_aside_dir() / "example__repo__718__opener-20200101T000000Z"
    old.mkdir(parents=True)

    def refuse(path, *a, **k):
        raise OSError("permission denied")

    monkeypatch.setattr(provision.shutil, "rmtree", refuse)
    wt = provision.provision(TARGET, "opener", "gemini/issue-718")
    assert provision.provision(TARGET, "opener", "claude/issue-718") == wt
    last = events()[-1]
    assert last["set_aside_prune"]["pruned"] == 0 and last["set_aside_prune"]["remaining"] == 1
    assert "permission denied" in last["set_aside_prune_error"] and old.exists()

    def unlistable(self):
        raise OSError("operation not permitted")

    monkeypatch.setattr(provision.Path, "iterdir", unlistable)
    event: dict = {}
    provision._prune_set_aside(event)
    assert event["set_aside_prune"]["entries"] == 0
    assert "operation not permitted" in event["set_aside_prune_error"]
