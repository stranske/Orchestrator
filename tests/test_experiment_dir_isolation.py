"""No test sees the host machine's stored experiments (#2177).

tests/conftest.py points ORCH_EXP_DIR at a private empty folder before any
test module imports exp_abcd, whose EXP_DIR is resolved from that variable
at import time.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

exp_abcd = pytest.importorskip("exp_abcd")
CONFTEST = Path(__file__).resolve().parent / "conftest.py"


def test_orch_exp_dir_is_the_private_folder_exp_abcd_uses():
    exp_dir = Path(os.environ["ORCH_EXP_DIR"])
    assert exp_dir.is_dir()
    assert Path(exp_abcd.EXP_DIR) == exp_dir


def test_orch_exp_dir_is_not_a_checkout_experiments_folder():
    exp_dir = Path(os.environ["ORCH_EXP_DIR"]).resolve()
    assert exp_dir.name != "experiments"
    assert not (exp_dir / "experiment-producer.json").exists()


def test_a_second_conftest_execution_in_the_same_process_keeps_orch_exp_dir():
    """tests/test_tracked_test_inputs.py loads conftest.py again under another name during
    collection. That re-run must reuse this process's private experiment folder rather than
    overwriting ORCH_EXP_DIR after exp_abcd already bound EXP_DIR (#2309), while a child process
    still receives its own isolated folder."""
    before = os.environ["ORCH_EXP_DIR"]
    spec = importlib.util.spec_from_file_location("exp_dir_isolation_second_execution", CONFTEST)
    assert spec is not None and spec.loader is not None
    second = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = second  # dataclasses resolve annotations through sys.modules
    try:
        spec.loader.exec_module(second)
    finally:
        sys.modules.pop(spec.name, None)
    assert os.environ["ORCH_EXP_DIR"] == before
    assert second._EXP_TEST_DIR == Path(before)
    assert Path(exp_abcd.EXP_DIR) == Path(os.environ["ORCH_EXP_DIR"])

    probe = (
        "import importlib.util, os, sys; "
        "spec = importlib.util.spec_from_file_location('exp_dir_child_cf', sys.argv[1]); "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules[spec.name] = mod; "
        "spec.loader.exec_module(mod); "
        "print(os.environ['ORCH_EXP_DIR'])"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(CONFTEST)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    child_dir = proc.stdout.strip()
    assert child_dir
    assert Path(child_dir) != Path(before)
    assert os.environ["ORCH_EXP_DIR"] == before
