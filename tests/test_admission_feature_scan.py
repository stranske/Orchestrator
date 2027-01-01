"""The admission preflight's dedup step reads the feature scan's findings (owner decision 2026-12-10).

`feature_scan.py` names reusable structures the feature registry never logged, and until this
wiring nothing acted on that list. The preflight now reports any such structure whose name matches
the spec's concept terms, read-only (`--apply` stays held) and fail-open, and each CLI run leaves one
line that `--scan-hits` counts: the wiring's pass number.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import pytest

import capability_admission as admission
import feature_scan
import features

GOOD = '"""{doc}"""\ndef _selftest():\n    pass\n'


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A scan root with three reusable structures and a registry that logs one other."""
    # conftest points ORCH_ADMISSION_PREFLIGHT_RUNS at this test's tmp_path; the record must
    # follow it, never the live state dir.
    assert admission.preflight_runs_path().parent == tmp_path
    root = tmp_path / "src"
    root.mkdir()
    (root / "stall_detector.py").write_text(GOOD.format(doc="Detect stalled lanes."))
    (root / "widget_lab.py").write_text(GOOD.format(doc="Unrelated widgets."))
    (root / "lane_watch.py").write_text(GOOD.format(doc="The spec's own entrypoint."))
    (root / "no_selftest.py").write_text('"""Docs only, not a reusable structure."""\n')
    registry = tmp_path / "features.json"
    registry.write_text(
        json.dumps(
            {
                "stall-watcher": {
                    "count": 3,
                    "maturity": "hardened",
                    "module": "watch.py",
                    "problem": "fixture",
                }
            }
        )
    )
    return root, registry


SPEC = {
    "capability_id": "capability:stall-alarm",
    "entrypoint": "lane_watch.py:main",
    "notes": "dedup: checked stall/watch; building new",
}


@pytest.fixture
def ready_spec():
    proposal = (
        admission.paths.TESTS_DIR
        / "rail_exercises/capability-admission-gate/arm-b/fixtures/admission_spec_ok.json"
    )
    return json.loads(proposal.read_text())


def test_preflight_names_an_unlogged_structure_that_matches_the_concept(tree):
    root, registry = tree
    result = admission.preflight(SPEC, scan_root=root, feature_registry=registry)
    scan = result["dedup_scan"]
    assert scan["status"] == "ok", scan
    by_name = {m["name"]: m for m in scan["matches"]}
    # The matching unlogged structure, with a file:line pointer at its docstring.
    assert by_name["stall-detector"]["at"] == "src/stall_detector.py:1"
    assert by_name["stall-detector"]["terms"] == ["stall"]
    assert by_name["stall-detector"]["summary"] == "Detect stalled lanes."
    # An unrelated module is not a match, and a non-qualifying module is never scanned.
    assert "widget-lab" not in by_name and "no-selftest" not in by_name
    # The spec's own entrypoint is shown, flagged, and NOT counted as a hit.
    assert by_name["lane-watch"]["own_entrypoint"] is True
    assert scan["hits"] == 1, scan
    # The registry is read too: `watch` (entrypoint stem) and `stall` both reach stall-watcher.
    assert [m["name"] for m in scan["registry_matches"]] == ["stall-watcher"]
    assert scan["registry_hits"] == 1
    # The dedup check's own detail carries the lead, so an author reading `checks` sees it.
    detail = result["checks"]["dedup_recorded"]["detail"]
    assert "exists at src/stall_detector.py:1" in detail, detail
    assert "your entrypoint lane_watch.py already exists" in detail, detail
    # Advisory only: a match never changes the admission verdict.
    bare = admission.preflight(SPEC, scan_root=root / "missing", feature_registry=registry)
    assert result["ready_to_build"] == bare["ready_to_build"]
    assert result["declarable_missing"] == bare["declarable_missing"]


def test_preflight_reports_a_matching_module_with_a_whitespace_only_docstring(tree):
    root, registry = tree
    (root / "stall_detector.py").write_text("\n\n" + GOOD.format(doc="\n    \t \n"))
    (root / "stall_report.py").write_text(GOOD.format(doc="Report stalled lanes."))

    code, out, err = _cli(
        [
            "--preflight",
            json.dumps(SPEC),
            "--scan-root",
            str(root),
            "--feature-registry",
            str(registry),
        ]
    )

    assert code == 0 and not err
    result = json.loads(out)
    scan = result["dedup_scan"]
    assert scan["status"] == "ok" and scan["hits"] == 2
    by_module = {row["module"]: row for row in scan["matches"]}
    match = by_module["stall_detector.py"]
    assert match["at"] == "src/stall_detector.py:3"
    assert match["summary"] == ""
    assert by_module["stall_report.py"]["summary"] == "Report stalled lanes."
    assert result["checks"]["dedup_recorded"]["ok"] is True


def test_the_scan_never_writes_the_registry(tree):
    root, registry = tree
    before = registry.read_bytes()
    with patch.object(features, "record_use", side_effect=AssertionError("wrote")), patch.object(
        feature_scan, "apply_scan", side_effect=AssertionError("applied")
    ):
        admission.preflight(SPEC, scan_root=root, feature_registry=registry)
    assert registry.read_bytes() == before


def test_a_scan_that_cannot_run_says_so_and_preflight_continues(tree):
    root, registry = tree
    with patch.object(feature_scan, "unlogged_structures", side_effect=OSError("disk gone")):
        result = admission.preflight(SPEC, scan_root=root, feature_registry=registry)
    scan = result["dedup_scan"]
    assert scan["status"] == "unavailable"
    assert scan["note"] == "feature_scan could not run (OSError: disk gone); dedup scan skipped"
    assert scan["hits"] == 0 and scan["matches"] == []
    assert result["checks"]["dedup_recorded"]["ok"] is True


def test_a_spec_with_no_concept_terms_is_named_not_scanned(tree):
    root, registry = tree
    scan = admission.existing_structures(
        {"capability_id": "capability:x"}, root=root, registry_path=registry
    )
    assert scan["status"] == "no_terms" and "concept_terms" in scan["note"]
    # An explicit concept_terms list is honoured.
    scan = admission.existing_structures(
        {"capability_id": "capability:x", "concept_terms": ["widgets"]},
        root=root,
        registry_path=registry,
    )
    assert [m["name"] for m in scan["matches"]] == ["widget-lab"]


def _cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv", ["capability_admission.py", *argv]):
        with redirect_stdout(out), redirect_stderr(err):
            code = admission.main()
    return code, out.getvalue(), err.getvalue()


def _preflight_process(
    spec: dict, *, cwd: pathlib.Path, scan_root: str | None = None, registry: str | None = None
) -> subprocess.CompletedProcess[str]:
    args = [
        sys.executable,
        str(admission.paths.MODULE_DIR / "capability_admission.py"),
        "--preflight",
        json.dumps(spec),
    ]
    if scan_root is not None:
        args.extend(["--scan-root", scan_root])
    if registry is not None:
        args.extend(["--feature-registry", registry])
    return subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_cli_preflight_records_one_line_and_scan_hits_counts_it(tree):
    root, registry = tree
    record = admission.preflight_runs_path()
    # Before any run the record is ABSENT, which is not "0 runs".
    code, out, _ = _cli(["--scan-hits"])
    assert code == 0 and "no record" in out and "0 of 0" not in out
    code, out, _ = _cli(
        [
            "--preflight",
            json.dumps(SPEC),
            "--scan-root",
            str(root),
            "--feature-registry",
            str(registry),
        ]
    )
    assert code == 0 and json.loads(out)["dedup_scan"]["hits"] == 1
    rows = [json.loads(line) for line in record.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["capability_id"] == "capability:stall-alarm"
    assert rows[0]["hits"] == 1 and rows[0]["scan_status"] == "ok"
    # A run with nothing to find is recorded too, and counted as a run without a hit.
    _cli(
        [
            "--preflight",
            json.dumps({"capability_id": "capability:zzzzz-nothing"}),
            "--scan-root",
            str(root),
            "--feature-registry",
            str(registry),
        ]
    )
    rep = admission.scan_hits()
    assert (rep["runs"], rep["runs_with_scan_hit"], rep["runs_with_registry_hit"]) == (2, 1, 1)
    code, out, _ = _cli(["--scan-hits"])
    assert "runs with >=1 feature_scan match: 1 of 2 runs" in out


def test_cli_preflight_reports_an_unavailable_scan_on_stderr(tree):
    root, registry = tree
    with patch.object(feature_scan, "unlogged_structures", side_effect=OSError("disk gone")):
        code, out, err = _cli(["--preflight", json.dumps(SPEC)])
    assert code == 0 and json.loads(out)["dedup_scan"]["status"] == "unavailable"
    assert err.strip().splitlines() == [
        "feature_scan could not run (OSError: disk gone); dedup scan skipped"
    ]
    assert admission.scan_hits()["scan_unavailable"] == 1


@pytest.mark.parametrize("both_overrides", [True, False], ids=["both-overrides", "single-override"])
@pytest.mark.parametrize(
    ("option", "path", "error"),
    [
        ("--scan-root", "src/missing", "NotADirectoryError"),
        ("--scan-root", "src/stall_detector.py", "NotADirectoryError"),
        ("--feature-registry", "missing.json", "FileNotFoundError"),
        ("--feature-registry", "missing-parent/features.json", "FileNotFoundError"),
    ],
)
def test_cli_preflight_rejects_unavailable_replay_paths(
    tree, ready_spec, option, path, error, both_overrides
):
    root, registry = tree
    spec = {**ready_spec, "concept_terms": ["stall"]}
    available = _preflight_process(
        spec, cwd=root.parent, scan_root=root.name, registry=registry.name
    )
    assert available.returncode == 0 and not available.stderr, available.stderr
    control = json.loads(available.stdout)
    assert control["ready_to_build"] is True
    assert control["dedup_scan"]["hits"] == control["dedup_scan"]["registry_hits"] == 1

    scan_root = root.name if both_overrides else None
    registry_path = registry.name if both_overrides else None
    if option == "--scan-root":
        scan_root = path
    else:
        registry_path = path
    run = _preflight_process(spec, cwd=root.parent, scan_root=scan_root, registry=registry_path)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    scan = result["dedup_scan"]
    assert scan["status"] == "unavailable", scan
    assert scan["reason"].startswith(f"{error}:") and path in scan["reason"]
    assert run.stderr.strip() == scan["note"]
    assert scan["matches"] == scan["registry_matches"] == []
    assert result["ready_to_build"] is True
    assert result["declarable_missing"] == control["declarable_missing"]
    assert result["checks"]["dedup_recorded"]["ok"] is True
    control_record, recorded = [
        json.loads(line) for line in admission.preflight_runs_path().read_text().splitlines()
    ]
    assert control_record["scan_status"] == "ok"
    assert recorded["scan_status"] == "unavailable"
    assert recorded["hits"] == recorded["registry_hits"] == 0


def test_cli_preflight_distinguishes_empty_replay_from_missing_inputs(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    registry = tmp_path / "features.json"
    registry.write_text("{}")

    empty = _preflight_process(SPEC, cwd=tmp_path, scan_root=root.name, registry=registry.name)
    assert empty.returncode == 0 and not empty.stderr, empty.stderr
    scan = json.loads(empty.stdout)["dedup_scan"]
    assert scan["status"] == "ok"
    assert scan["qualifying"] == scan["hits"] == scan["registry_hits"] == 0

    for scan_root, registry_name in [("absent", registry.name), (root.name, "absent.json")]:
        missing = _preflight_process(
            SPEC, cwd=tmp_path, scan_root=scan_root, registry=registry_name
        )
        assert missing.returncode == 0, missing.stderr
        scan = json.loads(missing.stdout)["dedup_scan"]
        assert scan["status"] == "unavailable", scan
        assert missing.stderr.strip() == scan["note"]

    summary = admission.scan_hits()
    assert summary["runs"] == 3
    assert summary["scan_unavailable"] == 2
    assert summary["runs_with_scan_hit"] == summary["runs_with_registry_hit"] == 0


@pytest.mark.parametrize(
    ("scan_root", "registry", "missing_path"),
    [
        ("missing", "features.json", "missing"),
        ("src", "absent.json", "absent.json"),
    ],
    ids=["missing-root", "missing-registry"],
)
def test_cli_preflight_validates_replay_paths_without_concept_terms(
    tree, scan_root, registry, missing_path
):
    root, snapshot = tree
    spec = {"capability_id": "capability:x"}
    control = _preflight_process(spec, cwd=root.parent, scan_root=root.name, registry=snapshot.name)
    assert control.returncode == 0 and not control.stderr, control.stderr
    expected = json.loads(control.stdout)
    assert expected["dedup_scan"]["status"] == "no_terms"

    replay = _preflight_process(spec, cwd=root.parent, scan_root=scan_root, registry=registry)
    assert replay.returncode == 0, replay.stderr
    result = json.loads(replay.stdout)
    scan = result["dedup_scan"]
    assert scan["status"] == "unavailable", scan
    assert missing_path in scan["reason"]
    assert replay.stderr.strip() == scan["note"]
    assert result["declarable_missing"] == expected["declarable_missing"]


def test_cli_preflight_distinguishes_empty_scan_root_from_current_directory(tree, monkeypatch):
    root, registry = tree
    monkeypatch.chdir(root)
    args = ["--preflight", json.dumps(SPEC), "--feature-registry", str(registry)]

    code, out, err = _cli([*args, "--scan-root", "."])
    assert code == 0 and not err
    assert json.loads(out)["dedup_scan"]["hits"] == 1

    code, out, err = _cli([*args, "--scan-root", ""])
    scan = json.loads(out)["dedup_scan"]
    assert code == 0 and scan["status"] == "unavailable", scan
    assert "scan root path is empty" in scan["reason"]
    assert scan["note"] in err
    assert admission.scan_hits()["scan_unavailable"] == 1


def test_cli_preflight_requires_the_explicit_registry_even_at_the_default_path(tree, monkeypatch):
    root, _ = tree
    missing = root.parent / "missing-features.json"
    monkeypatch.setenv("ORCH_FEATURES_PATH", str(missing))

    implicit = _preflight_process(SPEC, cwd=root.parent, scan_root=root.name)
    assert implicit.returncode == 0 and not implicit.stderr, implicit.stderr
    implicit_scan = json.loads(implicit.stdout)["dedup_scan"]
    assert implicit_scan["status"] == "ok"
    assert "stall-watcher" in {match["name"] for match in implicit_scan["registry_matches"]}

    explicit = _preflight_process(SPEC, cwd=root.parent, scan_root=root.name, registry=str(missing))
    assert explicit.returncode == 0, explicit.stderr
    explicit_scan = json.loads(explicit.stdout)["dedup_scan"]
    assert explicit_scan["status"] == "unavailable", explicit_scan
    assert explicit_scan["reason"].startswith("FileNotFoundError:")
    assert explicit_scan["registry_matches"] == []
    assert explicit.stderr.strip() == explicit_scan["note"]
    assert not missing.exists()


def test_cli_preflight_rejects_a_registry_removed_during_the_read(tree, monkeypatch):
    root, registry = tree
    open_file = os.open

    def remove_registry_at_open(path, flags, mode=0o777, *, dir_fd=None):
        if path == registry.name and dir_fd is not None:
            registry.unlink(missing_ok=True)
        return open_file(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", remove_registry_at_open)
    code, out, err = _cli(
        [
            "--preflight",
            json.dumps(SPEC),
            "--scan-root",
            str(root),
            "--feature-registry",
            str(registry),
        ]
    )

    result = json.loads(out)
    scan = result["dedup_scan"]
    assert not registry.exists()
    assert code == 0 and scan["status"] == "unavailable", scan
    assert scan["reason"].startswith("FileNotFoundError: registry not found:")
    assert scan["matches"] == scan["registry_matches"] == []
    assert err.strip() == scan["note"]
    assert result["checks"]["dedup_recorded"]["ok"] is True
    assert admission.scan_hits()["scan_unavailable"] == 1


def test_cli_preflight_reports_a_replay_root_that_cannot_be_listed(tree, monkeypatch):
    root, registry = tree
    scandir = os.scandir

    def fail_at_replay_root(path):
        if isinstance(path, (str, os.PathLike)) and pathlib.Path(path) == root:
            raise PermissionError("cannot list replay root")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", fail_at_replay_root)
    code, out, err = _cli(
        [
            "--preflight",
            json.dumps(SPEC),
            "--scan-root",
            str(root),
            "--feature-registry",
            str(registry),
        ]
    )
    scan = json.loads(out)["dedup_scan"]
    assert code == 0 and scan["status"] == "unavailable", scan
    assert scan["reason"] == "PermissionError: cannot list replay root"
    assert scan["note"] in err
    assert admission.scan_hits()["scan_unavailable"] == 1


def test_cli_preflight_reports_an_unreadable_replay_module(tree, monkeypatch):
    root, registry = tree
    module = root / "stall_detector.py"
    read_text = pathlib.Path.read_text

    def fail_at_module(path, *args, **kwargs):
        if path == module:
            raise PermissionError(f"cannot read {path.name}")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", fail_at_module)
    code, out, err = _cli(
        [
            "--preflight",
            json.dumps(SPEC),
            "--scan-root",
            str(root),
            "--feature-registry",
            str(registry),
        ]
    )

    result = json.loads(out)
    scan = result["dedup_scan"]
    assert code == 0 and scan["status"] == "unavailable", scan
    assert scan["reason"] == "PermissionError: cannot read stall_detector.py"
    assert scan["note"] in err
    assert scan["matches"] == scan["registry_matches"] == []
    assert result["checks"]["dedup_recorded"]["ok"] is True
    assert admission.scan_hits()["scan_unavailable"] == 1


@pytest.mark.parametrize(
    "invalid_terms", [42, 0, {"stall": True}], ids=["integer", "zero", "object"]
)
def test_cli_preflight_keeps_the_verdict_when_concept_terms_are_invalid(
    tree, ready_spec, invalid_terms
):
    root, registry = tree
    spec = {**ready_spec, "concept_terms": ["stall"]}
    valid = _preflight_process(spec, cwd=root.parent, scan_root=root.name, registry=registry.name)
    assert valid.returncode == 0 and not valid.stderr, valid.stderr
    expected = json.loads(valid.stdout)
    assert expected["ready_to_build"] is True
    assert expected["dedup_scan"]["hits"] == expected["dedup_scan"]["registry_hits"] == 1

    run = _preflight_process(
        {**spec, "concept_terms": invalid_terms},
        cwd=root.parent,
        scan_root=root.name,
        registry=registry.name,
    )
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    scan = result["dedup_scan"]
    assert result["ready_to_build"] == expected["ready_to_build"]
    assert result["declarable_missing"] == expected["declarable_missing"]
    assert scan["status"] == "unavailable" and "concept_terms" in scan["reason"]
    assert scan["matches"] == scan["registry_matches"] == []
    assert run.stderr.strip() == scan["note"]
    recorded = admission.scan_hits()
    assert (recorded["runs"], recorded["scan_unavailable"]) == (2, 1)
    assert recorded["runs_with_scan_hit"] == recorded["runs_with_registry_hit"] == 1


def test_scan_hits_window_and_unreadable_record(tmp_path):
    path = tmp_path / "runs.jsonl"
    now = 1_800_000_000
    path.write_text(
        "\n".join(
            [
                json.dumps({"ts": now - 40 * 86400, "hits": 2}),  # outside 30 d
                json.dumps({"ts": now - 86400, "hits": 1, "registry_hits": 0}),
                json.dumps({"ts": now - 3600, "hits": 0, "scan_status": "unavailable"}),
                "not json",
            ]
        )
        + "\n"
    )
    rep = admission.scan_hits(days=30, now=now, path=path)
    assert rep["status"] == "ok"
    assert (rep["runs"], rep["runs_with_scan_hit"], rep["scan_unavailable"]) == (2, 1, 1)
    assert rep["malformed_lines"] == 1
    # A directory where the record should be is unreadable: unmeasured, never zero.
    bad = tmp_path / "dir.jsonl"
    bad.mkdir()
    rep = admission.scan_hits(path=bad)
    assert rep["status"] == "unreadable"
    assert "unmeasured" in admission.format_scan_hits(rep)


def test_the_live_tree_scan_reads_this_checkout(monkeypatch, tmp_path):
    """Default root is the module directory: a spec about the scan finds the scan's neighbours."""
    empty = tmp_path / "features.json"
    empty.write_text("{}")
    scan = admission.existing_structures(
        {"capability_id": "capability:x", "concept_terms": ["admission"]}, registry_path=empty
    )
    assert scan["status"] == "ok", scan
    assert any(m["module"] == "capability_admission.py" for m in scan["matches"]), scan
    assert pathlib.Path(scan["scan_root"]) == pathlib.Path(feature_scan.HERE)
