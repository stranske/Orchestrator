"""No test sees the host machine's stored experiments (#2177).

tests/conftest.py points ORCH_EXP_DIR at a private empty folder before any
test module imports exp_abcd, whose EXP_DIR is resolved from that variable
at import time.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

exp_abcd = pytest.importorskip("exp_abcd")


def test_orch_exp_dir_is_the_private_folder_exp_abcd_uses():
    exp_dir = Path(os.environ["ORCH_EXP_DIR"])
    assert exp_dir.is_dir()
    assert Path(exp_abcd.EXP_DIR) == exp_dir


def test_orch_exp_dir_is_not_a_checkout_experiments_folder():
    exp_dir = Path(os.environ["ORCH_EXP_DIR"]).resolve()
    assert exp_dir.name != "experiments"
    assert not (exp_dir / "experiment-producer.json").exists()
