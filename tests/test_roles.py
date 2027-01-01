"""A backend whose program could not start spends no adjudicator attempt (#2387)."""

from __future__ import annotations

import json

from test_adjudicator_prompt_bounding import CASE, GOOD
from test_dispatcher import refuse_process_start
from test_offload_failure_evidence import isolated_offload

import dispatcher
import roles


def test_a_start_failure_is_not_counted_as_an_attempt(tmp_path, monkeypatch):
    isolated_offload(tmp_path, monkeypatch)
    refuse_process_start(monkeypatch)
    real_offload = dispatcher.offload
    asked = []

    def offload(backend, prompt, **kwargs):
        asked.append(backend)
        if backend == "cursor":
            return real_offload(backend, prompt, **kwargs)
        return {"run_id": "offload:codex:1", "exit": 0, "output": json.dumps(GOOD)}

    def route_role(name, cap=None, *, only=None, **kwargs):
        order = [b for b in ("cursor", "codex") if only is None or b in only]
        return {"agent": order[0]} if order else None

    monkeypatch.setattr(roles.dispatcher, "offload", offload)
    monkeypatch.setattr(roles, "route_role", route_role)
    monkeypatch.setattr(roles.feedback, "record_role_run", lambda **kwargs: None)
    monkeypatch.setattr(roles, "_role_capability_event", lambda *args, **kwargs: None)
    # With a cap of one, codex is asked only if cursor's failed start stayed out of `ran`.
    monkeypatch.setattr(roles, "ADJUDICATOR_MAX_BACKEND_ATTEMPTS", 1)

    result = roles.run_adjudicator_agent(case=CASE, dispatch=True, cwd=str(tmp_path))

    assert asked == ["cursor", "codex"]
    assert result["backend"] == "codex" and result["errors"] == []
    [failed_start] = result["fallback_attempts"]
    assert failed_start["backend"] == "cursor" and failed_start["environment"] is True
    assert "process start failed" in failed_start["errors"][0]
