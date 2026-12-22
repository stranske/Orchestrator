"""frontend-verifier's browser endpoint survives another process answering on 127.0.0.1:9222.

2026-12-20: every run since 2026-12-07 that asked `--doctor --start-browser` read
`browser_endpoint_connect_failed ... HTTP Error 404`, because the owner's own Chrome answers
`127.0.0.1:9222/json/version` with 404 while the dedicated verification Chrome listened only on
`[::1]:9222`. The browser start was the first broken step of the capability's value chain: a brief that
could not start its browser leaves no verdict, so `usable` stayed 0. The loopback alternates are one
list (`frontend_verify.LOOPBACK_ALTERNATES`), tried after the configured endpoint."""

from __future__ import annotations

import urllib.error

import pytest

import frontend_verify as fv

CDP = b'{"Browser":"Chrome/fixture","webSocketDebuggerUrl":"ws://fixture"}'


def _answers_only(host: str):
    """A fetch where only `host` is a DevTools endpoint and every other loopback name answers 404."""

    def fetch(url: str, timeout: float) -> bytes:
        if f"//{host}:9222/" in url:
            return CDP
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    return fetch


def test_candidates_keep_the_configured_endpoint_first():
    cands = fv.endpoint_candidates("http://127.0.0.1:9222")
    assert cands[0] == "http://127.0.0.1:9222"
    assert "http://[::1]:9222" in cands and "http://localhost:9222" in cands
    assert len(cands) == len(set(cands))


def test_non_loopback_endpoint_has_no_alternates():
    assert fv.endpoint_candidates("http://example.com:9222") == ["http://example.com:9222"]
    assert fv.endpoint_candidates(None) == []


def test_probe_finds_the_dedicated_browser_behind_a_404_on_127_0_0_1():
    probe = fv.probe_resolving_endpoint("http://127.0.0.1:9222", fetch_url=_answers_only("[::1]"))
    assert probe["reachable"] is True
    assert probe["endpoint"] == "http://[::1]:9222"
    assert probe["requested_endpoint"] == "http://127.0.0.1:9222"


def test_probe_reports_the_configured_failure_when_nothing_answers():
    def refuse(url, timeout):
        raise OSError("refused")

    probe = fv.probe_resolving_endpoint("http://127.0.0.1:9222", fetch_url=refuse)
    assert probe["reachable"] is False
    assert probe["endpoint"] == "http://127.0.0.1:9222"
    assert probe["diagnostic"] == "browser_endpoint_connect_failed"


def test_doctor_is_ready_and_does_not_start_a_second_browser(tmp_path):
    helper = tmp_path / "verify.mjs"
    helper.write_text("// fixture\n", encoding="utf-8")
    started: list[str] = []

    def start(endpoint, **kwargs):  # pragma: no cover - must not run
        started.append(endpoint)
        return {"attempted": True, "ok": False}

    out = fv.doctor(
        browser_endpoint="http://127.0.0.1:9222",
        require_browser_endpoint=True,
        start_browser=True,
        fetch_url=_answers_only("[::1]"),
        helper_path=helper,
        node_path="/usr/bin/node",
        start_func=start,
    )
    assert out["status"] == "ready" and out["ok"] is True
    assert out["browser_endpoint"]["endpoint"] == "http://[::1]:9222"
    assert started == []


def test_verify_hands_the_helper_the_endpoint_that_answers(tmp_path, monkeypatch):
    helper = tmp_path / "verify.mjs"
    helper.write_text("// fixture\n", encoding="utf-8")
    seen: list[list[str]] = []

    class Done:
        stdout = '{"ok": true, "url": "http://x/"}'
        stderr = ""
        returncode = 0

    monkeypatch.setattr(fv, "VERIFY_JS", helper)
    monkeypatch.setattr(fv, "VERIFY_DIR", tmp_path)
    monkeypatch.setattr(fv.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(fv, "probe_browser_endpoint", _probe_through(_answers_only("[::1]")))
    monkeypatch.setattr(fv.subprocess, "run", lambda argv, **kw: seen.append(argv) or Done())
    out = fv.verify("http://x/", browser_endpoint="http://127.0.0.1:9222")
    assert out["ok"] is True
    assert seen[0][-2:] == ["--browser-endpoint", "http://[::1]:9222"], seen


def _probe_through(fetch):
    real = fv.probe_browser_endpoint
    return lambda endpoint, fetch_url=None, timeout=2.0: real(
        endpoint, fetch_url=fetch, timeout=timeout
    )


@pytest.mark.parametrize("host", ["[::1]", "localhost"])
def test_either_loopback_name_is_found(host):
    probe = fv.probe_resolving_endpoint("http://127.0.0.1:9222", fetch_url=_answers_only(host))
    assert probe["reachable"] is True and probe["endpoint"] == f"http://{host}:9222"
