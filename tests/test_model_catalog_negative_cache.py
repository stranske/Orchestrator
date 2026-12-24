"""A failed `agy models` probe must not be repeated on every lookup (#1978)."""

import subprocess

import adapters


def _wire(monkeypatch, tmp_path, calls, now):
    monkeypatch.setenv("ORCH_MODEL_PROBE", "1")
    monkeypatch.setitem(adapters.MODEL_CATALOG_PROBES, "negtest", ["catalog"])
    cache = tmp_path / "cache" / "models.json"
    monkeypatch.setattr(adapters, "_catalog_cache_path", lambda _agent: cache)
    monkeypatch.setattr(adapters.time, "time", lambda: now[0])
    adapters._ADVERTISED_MEMO.pop("negtest", None)

    def run(*args, **kwargs):
        calls.append(args[0])
        if calls_fail[0]:
            return subprocess.CompletedProcess(args[0], 1, "", "Authentication required")
        return subprocess.CompletedProcess(args[0], 0, "model-id\tReadable Model\n", "")

    calls_fail = [True]
    monkeypatch.setattr(adapters.subprocess, "run", run)
    return cache, calls_fail


def test_failed_probe_is_not_repeated_within_the_window(monkeypatch, tmp_path):
    calls, now = [], [1000.0]
    cache, _fail = _wire(monkeypatch, tmp_path, calls, now)
    try:
        for _ in range(10):
            assert adapters.advertised_models("negtest") == []
        assert len(calls) == 1, calls
        assert not cache.exists(), "a failed probe must never reach the disk cache"
    finally:
        adapters._ADVERTISED_MEMO.pop("negtest", None)


def test_probe_runs_again_after_the_window(monkeypatch, tmp_path):
    calls, now = [], [1000.0]
    _cache, calls_fail = _wire(monkeypatch, tmp_path, calls, now)
    try:
        assert adapters.advertised_models("negtest") == []
        assert len(calls) == 1
        now[0] += 301  # past the 300s negative-cache window
        calls_fail[0] = False
        assert adapters.advertised_models("negtest") == ["model-id"]
        assert len(calls) == 2, calls
    finally:
        adapters._ADVERTISED_MEMO.pop("negtest", None)
