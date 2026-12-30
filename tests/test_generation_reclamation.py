"""Reclamation of retained mirror generations (scripts/install_verified_snapshot.py).

Publication retained every generation forever; by 2026-12-24 one machine held 503 of them and the
disk reached 2 GB free. These tests pin what reclamation keeps, that it prints the same line shape
when fully drained, and that it reclaims nothing when a reference source cannot be read.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

import pytest
from scripts import install_verified_snapshot as installer

import paths

INSTALLER = paths.REPO_ROOT / "scripts" / "install_verified_snapshot.py"
HOUR = 3600.0
NOW = 1_700_000_000.0  # in the past: macOS moves st_birthtime only backwards


def _generation(mirror: Path, index: int, created: float) -> Path:
    tree = mirror.parent / f"{mirror.name}.generation-{index:032x}"
    (tree / "docs").mkdir(parents=True)
    (tree / "module.py").write_text(f"VALUE = {index}\n")
    os.utime(tree, (created, created))
    return tree


def _point(mirror: Path, tree: Path) -> None:
    if mirror.is_symlink():
        mirror.unlink()
    mirror.symlink_to(tree.name, target_is_directory=True)


def _link(source: Path, relative: str, target: Path) -> None:
    (source / relative).parent.mkdir(parents=True, exist_ok=True)
    (source / relative).symlink_to(target / relative)


def _mirror(
    tmp_path: Path, count: int, *, newest_age_hours: float = 48.0
) -> tuple[Path, list[Path]]:
    """`count` generations one day apart, the newest `newest_age_hours` old and live."""
    mirror = tmp_path / "orchestrator-mirror"
    first = NOW - newest_age_hours * HOUR - (count - 1) * 24 * HOUR
    trees = [_generation(mirror, index, first + index * 24 * HOUR) for index in range(count)]
    _point(mirror, trees[-1])
    return mirror, trees


def _no_processes(_pattern: re.Pattern[str]) -> set[str]:
    return set()


def _reclaim(mirror: Path, tmp_path: Path, **overrides) -> str:
    options = {
        "now": lambda: NOW,
        "process_names": _no_processes,
        "evidence_dirs": [tmp_path / "evidence"],
    }
    options.update(overrides)
    return installer.reclaim_generations(mirror, **options)


def _names(mirror: Path) -> set[str]:
    return {tree.name for tree in installer._retained_trees(mirror)}


def _enforces_dac_permissions(path: Path) -> bool:
    probe = path / f".dac-probe-{os.getpid()}"
    try:
        probe.mkdir(exist_ok=True)
        probe.chmod(0o000)
        try:
            probe.stat()
            return False
        except OSError:
            return True
    except OSError:
        return False
    finally:
        with suppress(OSError):
            probe.chmod(0o700)
            probe.rmdir()


def test_creation_time_follows_backdated_utime(tmp_path):
    # The fixtures order generations by backdating; on macOS that must move st_birthtime too.
    tree = tmp_path / "tree"
    tree.mkdir()
    os.utime(tree, (NOW - 100 * HOUR, NOW - 100 * HOUR))
    assert installer._created(tree) == pytest.approx(NOW - 100 * HOUR)


def test_fully_drained_mirror_prints_zero_not_silence(tmp_path):
    mirror, trees = _mirror(tmp_path, 3)
    line = _reclaim(mirror, tmp_path)
    assert line == (
        "generations: kept 3 (live 1, newest 2, grace 0, process 0, evidence 0, linked 0), "
        "reclaimable 0 (0.0 GB), reclaimed 0 (0.0 GB), failed 0"
    )
    assert _names(mirror) == {tree.name for tree in trees}


def test_unreferenced_old_generations_are_removed_and_counted(tmp_path):
    mirror, trees = _mirror(tmp_path, 6)
    line = _reclaim(mirror, tmp_path)
    assert _names(mirror) == {tree.name for tree in trees[-3:]}
    assert "reclaimable 3 " in line and "reclaimed 3 " in line and "failed 0" in line
    assert not list(tmp_path.glob("*.reclaiming-*"))


def test_every_reference_keeps_its_generation(tmp_path):
    mirror, trees = _mirror(tmp_path, 10)
    # A live runtime directory points into an old generation, which points into an older one.
    _link(trees[-1], "docs/reports", trees[2])
    _link(trees[2], "docs/reports", trees[1])
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence" / "proof.json").write_text(f'{{"tree": "{trees[4]}"}}')
    (tmp_path / "evidence" / "huge.log").write_text(
        str(trees[5]) + " " * installer.EVIDENCE_MAX_BYTES
    )
    (tmp_path / "evidence" / "binary.bin").write_text(str(trees[6]))
    pinned = trees[3].name

    line = _reclaim(mirror, tmp_path, process_names=lambda pattern: {pinned, "unrelated"})

    kept = _names(mirror)
    assert kept == {trees[index].name for index in (1, 2, 3, 4, 7, 8, 9)}
    assert "(live 1, newest 2, grace 0, process 1, evidence 1, linked 2)" in line
    assert "reclaimed 3 " in line


def test_grace_counts_from_supersession_not_creation(tmp_path):
    mirror = tmp_path / "orchestrator-mirror"
    old = _generation(mirror, 0, NOW - 400 * HOUR)
    middle = _generation(mirror, 1, NOW - 300 * HOUR)
    replaced_recently = _generation(mirror, 2, NOW - 200 * HOUR)
    newer = [_generation(mirror, 3 + index, NOW - (2 - index) * HOUR) for index in range(3)]
    _point(mirror, newer[-1])
    line = _reclaim(mirror, tmp_path)
    # replaced_recently is 200 h old but was superseded 2 h ago by newer[0].
    assert _names(mirror) == {replaced_recently.name, *(tree.name for tree in newer)}
    assert "grace 1" in line
    assert not old.exists() and not middle.exists()


def test_unreadable_process_list_reclaims_nothing_and_says_so(tmp_path, monkeypatch, capsys):
    mirror, trees = _mirror(tmp_path, 6)

    def broken(_pattern):
        raise installer.ReclaimUnmeasurable("cannot list processes with lsof: exit 2, 0 bytes")

    monkeypatch.setattr(installer, "_process_names", broken)
    monkeypatch.setenv(installer.EVIDENCE_DIRS_ENV, str(tmp_path / "evidence"))
    installer.reclaim_after_publication(mirror)
    assert _names(mirror) == {tree.name for tree in trees}
    assert capsys.readouterr().err == (
        "generations: NOT RECLAIMED, 6 retained, reclaimable unknown: "
        "cannot list processes with lsof: exit 2, 0 bytes\n"
    )


def test_process_listing_failure_is_unmeasurable_not_empty(monkeypatch):
    def fake_run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="denied")

    monkeypatch.setattr(installer.subprocess, "run", fake_run)
    with pytest.raises(installer.ReclaimUnmeasurable, match="exit 1, 0 bytes"):
        installer._process_names(re.compile("x"))


def test_process_listing_reads_argv_environment_and_open_files(monkeypatch):
    outputs = {
        "ps": "python /m/orchestrator-mirror.generation-" + "a" * 32 + "/tick.py\n"
        "bash ORCH_PUBLICATION_GENERATION=/m/orchestrator-mirror.generation-" + "b" * 32 + "\n",
        "lsof": "p1\nfcwd\nn/m/orchestrator-mirror.generation-" + "c" * 32 + "/docs\n",
    }

    def fake_run(command, **_kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=outputs[command[0]], stderr="")

    monkeypatch.setattr(installer.subprocess, "run", fake_run)
    pattern = installer._generation_pattern(Path("/m/orchestrator-mirror"))
    assert installer._process_names(pattern) == {
        f"orchestrator-mirror.generation-{letter * 32}" for letter in "abc"
    }


def test_reader_that_appears_between_passes_keeps_its_generation(tmp_path):
    mirror, trees = _mirror(tmp_path, 6)
    calls = []

    def late_reader(_pattern):
        calls.append(None)
        return set() if len(calls) == 1 else {trees[0].name}

    line = _reclaim(mirror, tmp_path, process_names=late_reader)
    assert len(calls) == 2
    assert trees[0].exists()
    assert not trees[1].exists() and not trees[2].exists()
    assert "process 1" in line and "reclaimed 2 " in line


def test_lock_is_held_only_for_the_confirming_pass(tmp_path):
    mirror, trees = _mirror(tmp_path, 5)
    lock = mirror.parent / f".{mirror.name}.publish.lock"
    held = []

    def probe(_pattern):
        with lock.open("a") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                held.append(False)
        return set()

    _reclaim(mirror, tmp_path, process_names=probe)
    assert held == [False, True]


def test_interrupted_removal_is_finished_by_the_next_run(tmp_path):
    mirror, trees = _mirror(tmp_path, 3)
    leftover = mirror.parent / f"{mirror.name}.reclaiming-{'d' * 32}"
    (leftover / "deep").mkdir(parents=True)
    (leftover / "deep" / "file").write_text("x")
    line = _reclaim(mirror, tmp_path)
    assert not leftover.exists()
    assert line.endswith("failed 0, 1 interrupted removals retried")


def test_dry_run_reports_without_removing(tmp_path):
    mirror, trees = _mirror(tmp_path, 6)
    line = _reclaim(mirror, tmp_path, dry_run=True)
    assert _names(mirror) == {tree.name for tree in trees}
    assert "reclaimable 3 " in line and "reclaimed 0 " in line and line.endswith("[dry run]")


def test_symlinks_named_like_generations_are_never_followed_or_removed(tmp_path):
    mirror, trees = _mirror(tmp_path, 5)
    alias = mirror.parent / f"{mirror.name}.generation-{'e' * 32}"
    alias.symlink_to(trees[0].name, target_is_directory=True)
    _reclaim(mirror, tmp_path)
    assert alias.is_symlink()
    assert alias.name not in _names(mirror)


def test_cli_reclaim_refuses_a_plain_directory_mirror(tmp_path):
    mirror = tmp_path / "orchestrator-mirror"
    mirror.mkdir()
    result = subprocess.run(
        [sys.executable, "-I", str(INSTALLER), str(mirror), "--reclaim", "--dry-run"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3
    assert "NOT RECLAIMED, 0 retained, reclaimable unknown: the mirror is not a generation" in (
        result.stderr
    )


def test_cli_rejects_dry_run_without_reclaim(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", str(INSTALLER), str(tmp_path), "--dry-run"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "--dry-run applies only to --reclaim" in result.stderr


def _minimal_snapshot(tmp_path: Path) -> Path:
    snapshot = tmp_path / "snapshot"
    (snapshot / "scripts").mkdir(parents=True)
    (snapshot / "tests").mkdir()
    (snapshot / "docs").mkdir()
    (snapshot / "orchestrate.sh").write_text("#!/bin/sh\necho ok\n")
    (snapshot / "orchestrate.sh").chmod(0o755)
    (snapshot / "module.py").write_text("VALUE = 'new'\n")
    (snapshot / "scripts" / INSTALLER.name).write_bytes(INSTALLER.read_bytes())
    (snapshot / "scripts" / INSTALLER.name).chmod(0o755)
    (snapshot / "docs" / "guide.md").write_text("guide\n")
    (snapshot / ".docs-shipped.txt").write_text("docs/guide.md\n")
    return snapshot


def test_install_preserves_older_superseded_live_generation_with_newer_abandoned_trees(
    tmp_path, monkeypatch
):
    """Publishing G3 while older G0 is live and newer abandoned G1/G2 (>6h) exist keeps G0."""
    import time

    mirror = tmp_path / "orchestrator-mirror"
    now = time.time()
    g0 = _generation(mirror, 0, now - 48 * HOUR)
    g1 = _generation(mirror, 1, now - 36 * HOUR)
    g2 = _generation(mirror, 2, now - 24 * HOUR)
    _point(mirror, g0)

    snapshot = _minimal_snapshot(tmp_path)
    expected_digest = installer.snapshot_digest(snapshot)
    monkeypatch.setattr(installer, "_process_names", _no_processes)
    monkeypatch.setenv(installer.EVIDENCE_DIRS_ENV, str(tmp_path / "evidence"))

    assert installer.install(snapshot, mirror, expected_digest) == 0

    live_name = Path(os.readlink(mirror)).name
    assert live_name not in {g0.name, g1.name, g2.name}
    # G0 was just superseded: rollback target for step-5 smoke check and reader grace window.
    assert g0.is_dir(), f"just-superseded generation {g0.name} was deleted immediately on install"

    # A follow-up standalone reclaim right after install (during step-5 smoke or grace) also keeps G0.
    line = installer.reclaim_generations(
        mirror,
        now=time.time,
        process_names=_no_processes,
        evidence_dirs=[tmp_path / "evidence"],
    )
    assert (
        g0.is_dir()
    ), f"just-superseded generation {g0.name} was deleted by follow-up reclaim: {line}"

    # After 3+ newer generations and >6h past supersession, G0 is reclaimable (no permanent leak).
    g4 = _generation(mirror, 4, now + 1 * HOUR)
    g5 = _generation(mirror, 5, now + 2 * HOUR)
    g6 = _generation(mirror, 6, now + 3 * HOUR)
    _point(mirror, g6)
    later = installer.reclaim_generations(
        mirror,
        now=lambda: now + 10 * HOUR,
        process_names=_no_processes,
        evidence_dirs=[tmp_path / "evidence"],
    )
    assert not g0.exists(), f"expired superseded generation {g0.name} was not reclaimed: {later}"
    assert _names(mirror) == {g4.name, g5.name, g6.name}


def test_linked_names_fails_closed_on_unreadable_directory(tmp_path, monkeypatch):
    mirror, trees = _mirror(tmp_path, 6)
    secret = trees[-1] / "docs" / "restricted"
    secret.mkdir(parents=True)
    (secret / "backing").symlink_to(trees[0] / "docs")
    pattern = installer._generation_pattern(mirror)

    def walk_invokes_onerror(top, *args, **kwargs):
        onerror = kwargs.get("onerror")
        error = PermissionError(errno.EACCES, "injected walk failure", str(top))
        if onerror is None:
            raise error
        onerror(error)
        raise AssertionError("onerror must raise ReclaimUnmeasurable")

    monkeypatch.setattr(os, "walk", walk_invokes_onerror)
    with pytest.raises(installer.ReclaimUnmeasurable):
        installer._linked_names(trees[-1], pattern)

    monkeypatch.undo()
    real_lstat = os.lstat

    def lstat_raises(path, *args, **kwargs):
        if Path(path) == secret / "backing":
            raise PermissionError("injected lstat failure")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat_raises)
    with pytest.raises(installer.ReclaimUnmeasurable):
        installer._linked_names(trees[-1], pattern)

    real_readlink = os.readlink

    def readlink_raises(path):
        if Path(path) == secret / "backing":
            raise PermissionError("injected readlink failure")
        return real_readlink(path)

    monkeypatch.setattr(os, "readlink", readlink_raises)
    with pytest.raises(installer.ReclaimUnmeasurable):
        installer._linked_names(trees[-1], pattern)

    real_stat = Path.stat

    def stat_raises(self, *args, **kwargs):
        if self == secret:
            raise PermissionError("injected stat failure")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_raises)
    with pytest.raises(installer.ReclaimUnmeasurable):
        installer._linked_names(trees[-1], pattern)

    if _enforces_dac_permissions(tmp_path):
        secret.chmod(0o000)
        try:
            with pytest.raises(installer.ReclaimUnmeasurable):
                installer._linked_names(trees[-1], pattern)
            with pytest.raises(installer.ReclaimUnmeasurable):
                _reclaim(mirror, tmp_path)
        finally:
            secret.chmod(0o700)
        assert _names(mirror) == {tree.name for tree in trees}

        secret.chmod(0o444)
        try:
            with pytest.raises(installer.ReclaimUnmeasurable):
                installer._linked_names(trees[-1], pattern)
        finally:
            secret.chmod(0o700)


def test_evidence_names_fails_closed_on_unreadable_directory(tmp_path, monkeypatch):
    mirror, trees = _mirror(tmp_path, 6)
    evidence_root = tmp_path / "evidence"
    restricted = evidence_root / "restricted"
    restricted.mkdir(parents=True)
    (restricted / "proof.json").write_text(f'{{"tree": "{trees[0]}"}}\n')
    pattern = installer._generation_pattern(mirror)

    def walk_invokes_onerror(top, *args, **kwargs):
        onerror = kwargs.get("onerror")
        error = PermissionError(errno.EACCES, "injected walk failure", str(top))
        if onerror is None:
            raise error
        onerror(error)
        raise AssertionError("onerror must raise ReclaimUnmeasurable")

    monkeypatch.setattr(os, "walk", walk_invokes_onerror)
    with pytest.raises(installer.ReclaimUnmeasurable):
        installer._evidence_names([evidence_root], pattern)

    monkeypatch.undo()
    real_stat = Path.stat

    def stat_raises(self, *args, **kwargs):
        if self == evidence_root:
            raise PermissionError("injected stat failure")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_raises)
    with pytest.raises(installer.ReclaimUnmeasurable):
        installer._evidence_names([evidence_root], pattern)

    if _enforces_dac_permissions(tmp_path):
        restricted.chmod(0o000)
        try:
            with pytest.raises(installer.ReclaimUnmeasurable):
                installer._evidence_names([evidence_root], pattern)
            with pytest.raises(installer.ReclaimUnmeasurable):
                _reclaim(mirror, tmp_path)
        finally:
            restricted.chmod(0o700)
        assert _names(mirror) == {tree.name for tree in trees}

        evidence_root.chmod(0o000)
        try:
            with pytest.raises(installer.ReclaimUnmeasurable):
                installer._evidence_names([evidence_root], pattern)
            with pytest.raises(installer.ReclaimUnmeasurable):
                installer._evidence_names([restricted], pattern)
        finally:
            evidence_root.chmod(0o700)


def test_plan_reclamation_pins_superseded_and_its_transitive_links(tmp_path):
    mirror = tmp_path / "orchestrator-mirror"
    backing = _generation(mirror, 0, NOW - 96 * HOUR)
    g0 = _generation(mirror, 1, NOW - 48 * HOUR)
    g1 = _generation(mirror, 2, NOW - 36 * HOUR)
    g2 = _generation(mirror, 3, NOW - 24 * HOUR)
    g3 = _generation(mirror, 4, NOW)
    _link(g0, "docs/reports", backing)
    _point(mirror, g3)

    plan = installer.plan_reclamation(
        mirror,
        now=NOW,
        process_names=_no_processes,
        evidence_dirs=[tmp_path / "evidence"],
        superseded=g0.name,
    )
    assert plan.kept[g3.name] == "live"
    assert plan.kept[g1.name] == "newest"
    assert plan.kept[g2.name] == "newest"
    assert plan.kept[g0.name] == "grace"
    assert plan.kept[backing.name] == "linked"
    assert plan.reclaimable == []


def test_install_pins_superseded_even_if_utime_fails(tmp_path, monkeypatch):
    import time

    mirror = tmp_path / "orchestrator-mirror"
    now = time.time()
    g0 = _generation(mirror, 0, now - 48 * HOUR)
    _generation(mirror, 1, now - 36 * HOUR)
    _generation(mirror, 2, now - 24 * HOUR)
    _point(mirror, g0)

    snapshot = _minimal_snapshot(tmp_path)
    expected_digest = installer.snapshot_digest(snapshot)
    monkeypatch.setattr(installer, "_process_names", _no_processes)
    monkeypatch.setenv(installer.EVIDENCE_DIRS_ENV, str(tmp_path / "evidence"))

    real_utime = os.utime

    def fail_utime(path, *args, **kwargs):
        if Path(path) == g0:
            raise PermissionError("injected utime failure")
        return real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", fail_utime)
    assert installer.install(snapshot, mirror, expected_digest) == 0
    assert g0.is_dir()
    assert installer._superseded_record_path(mirror).is_file()

    line = installer.reclaim_generations(
        mirror,
        now=time.time,
        process_names=_no_processes,
        evidence_dirs=[tmp_path / "evidence"],
    )
    assert g0.is_dir(), f"standalone reclaim deleted superseded {g0.name}: {line}"

    g4 = _generation(mirror, 4, now + 1 * HOUR)
    g5 = _generation(mirror, 5, now + 2 * HOUR)
    g6 = _generation(mirror, 6, now + 3 * HOUR)
    _point(mirror, g6)
    later = installer.reclaim_generations(
        mirror,
        now=lambda: now + 10 * HOUR,
        process_names=_no_processes,
        evidence_dirs=[tmp_path / "evidence"],
    )
    assert not g0.exists(), f"expired superseded generation {g0.name} was not reclaimed: {later}"
    assert _names(mirror) == {g4.name, g5.name, g6.name}


def _linked_tree_with_code(tmp_path: Path) -> tuple[Path, list[Path]]:
    """The live tree links into the oldest one, which holds code, documents and results."""
    mirror, trees = _mirror(tmp_path, 6)
    old = trees[0]
    for relative in (
        "orchestrate.sh",
        "tests/test_module.py",
        "scripts/tool.py",
        "__pycache__/module.pyc",
        "docs/guide/shipped.md",
        "docs/guide/written-while-live.md",
        "experiments/tick-1/result.json",
        "notes.txt",
    ):
        (old / relative).parent.mkdir(parents=True, exist_ok=True)
        (old / relative).write_text(relative)
    (old / ".docs-shipped.txt").write_text("docs/guide/shipped.md\n")
    os.utime(old, (NOW - 168 * HOUR, NOW - 168 * HOUR))
    _link(trees[-1], "experiments/tick-1", old)
    return mirror, trees


def _files(tree: Path) -> set[str]:
    return {str(path.relative_to(tree)) for path in tree.rglob("*") if path.is_file()}


DATA = {
    ".docs-shipped.txt",
    "docs/guide/written-while-live.md",
    "experiments/tick-1/result.json",
    "notes.txt",
}


def test_a_linked_tree_loses_its_code_and_keeps_its_data(tmp_path):
    mirror, trees = _linked_tree_with_code(tmp_path)
    old = trees[0]
    before = old.stat().st_mtime_ns

    line = _reclaim(mirror, tmp_path)

    assert _files(old) == DATA
    assert not (old / "tests").exists() and not (old / "scripts").exists()
    assert (mirror / "experiments/tick-1/result.json").read_text() == (
        "experiments/tick-1/result.json"
    )
    # A changed age would make the old tree one of the `newest` and push out a real one.
    assert old.stat().st_mtime_ns == before
    assert "reclaimed 2 " in line and "failed 0" in line
    assert "of 1 linked trees 1 still held code" in line
    assert line.endswith("reduced to their data 1")

    again = _reclaim(mirror, tmp_path)
    assert again.endswith(
        "failed 0; of 1 linked trees 0 still held code (0.0 GB), reduced to their data 0"
    )
    assert _files(old) == DATA


@pytest.mark.parametrize("reference", ["process", "process in the second pass", "evidence"])
def test_a_linked_tree_with_another_reference_keeps_its_code(tmp_path, reference):
    mirror, trees = _linked_tree_with_code(tmp_path)
    old = trees[0]
    before = _files(old)
    passes = []

    def processes(_pattern):
        passes.append(reference)
        first_seen = {"process": 1, "process in the second pass": 2}.get(reference)
        return {old.name} if first_seen and len(passes) >= first_seen else set()

    if reference == "evidence":
        (tmp_path / "evidence").mkdir()
        (tmp_path / "evidence" / "proof.md").write_text(f"proved with {old}/module.py")

    line = _reclaim(mirror, tmp_path, process_names=processes)
    assert _files(old) == before
    assert "still held code" not in line or "of 1 linked trees 0 still held code" in line


def test_a_dry_run_counts_the_code_of_linked_trees_and_removes_nothing(tmp_path):
    mirror, trees = _linked_tree_with_code(tmp_path)
    before = _files(trees[0])
    line = _reclaim(mirror, tmp_path, dry_run=True)
    assert _files(trees[0]) == before
    assert "of 1 linked trees 1 still held code" in line and "reduced to their data 0" in line


def test_a_tree_without_a_readable_document_list_keeps_its_documents(tmp_path):
    mirror, trees = _linked_tree_with_code(tmp_path)
    (trees[0] / ".docs-shipped.txt").write_text("../escape\n")
    line = _reclaim(mirror, tmp_path)
    assert _files(trees[0]) == DATA | {"docs/guide/shipped.md"}
    assert "failed 0" in line


def test_a_copied_agent_log_is_no_evidence_but_a_proof_beside_it_is(tmp_path):
    mirror, trees = _mirror(tmp_path, 6)
    program = tmp_path / "evidence" / "research-program"
    (program / "unitdirs" / "unit" / "snapshot").mkdir(parents=True)
    listing = "\n".join(str(tree) for tree in trees)
    (program / "unitdirs" / "unit" / "snapshot" / "agent.log").write_text(listing)
    (program / "report.md").write_text(f"proved with {trees[1]}")
    line = _reclaim(mirror, tmp_path)
    assert _names(mirror) == {trees[1].name, *(tree.name for tree in trees[-3:])}
    assert "evidence 1," in line
