"""An offload whose process never started says so, and one that did start never denies it (#2387)."""

from __future__ import annotations

import subprocess

import pytest
from test_offload_failure_evidence import isolated_offload

import dispatcher

# The class itself: conftest replaces `subprocess.Popen` with a guard function during each test.
REAL_POPEN = subprocess.Popen


def refuse_process_start(monkeypatch) -> None:
    """Every agent shell fails to start; any other local process is untouched."""

    popen = subprocess.Popen

    def refusing_popen(args, *rest, **kwargs):
        if list(args)[:2] == ["bash", "-lc"]:
            raise OSError("fixture cannot start")
        return popen(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", refusing_popen)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return isolated_offload(tmp_path, monkeypatch)


@pytest.mark.parametrize("observed", [False, True])
def test_a_program_that_cannot_start_reports_process_started_false(
    workspace, monkeypatch, observed
):
    refuse_process_start(monkeypatch)
    callback = {"process_started_callback": lambda event: None} if observed else {}
    result = dispatcher.offload("cursor", "inspect", cwd=str(workspace), **callback)
    assert result["exit"] == 126
    assert "process start failed: fixture cannot start" in result["error"]
    assert result["process_started"] is False


@pytest.mark.parametrize("observed", [False, True])
def test_an_os_error_after_the_start_reports_process_started_true(workspace, monkeypatch, observed):
    def broken_read(self, *args, **kwargs):
        raise OSError("fixture pipe read failed")

    monkeypatch.setattr(dispatcher.adapters, "build_command", lambda *a, **k: ["true"])
    if observed:
        # The birth probe and the cleanup also read through Popen, so fail the last step instead.
        def finished(event):
            raise OSError("fixture pipe read failed")

        callbacks = {
            "process_started_callback": lambda event: None,
            "process_finished_callback": finished,
        }
    else:
        monkeypatch.setattr(REAL_POPEN, "_communicate", broken_read)
        callbacks = {}
    result = dispatcher.offload("cursor", "inspect", cwd=str(workspace), timeout=30, **callbacks)
    assert result["exit"] == 126
    assert "process failed after start: fixture pipe read failed" in result["error"]
    assert result["process_started"] is True


def test_a_retry_that_cannot_start_keeps_the_earlier_start(workspace, monkeypatch):
    outcomes = iter(
        [
            subprocess.CompletedProcess(["bash"], 1, "", "connection reset by peer"),
            OSError("fixture cannot start"),
        ]
    )

    def run(*args, **kwargs):
        outcome = next(outcomes)
        if isinstance(outcome, OSError):
            raise outcome
        return outcome

    monkeypatch.setattr(dispatcher.subprocess, "run", run)
    monkeypatch.setattr(dispatcher.time, "sleep", lambda seconds: None)
    result = dispatcher.offload("cursor", "inspect", cwd=str(workspace), max_network_retries=1)
    assert result["attempts"] == 2 and result["exit"] == 126
    assert result["process_started"] is True
