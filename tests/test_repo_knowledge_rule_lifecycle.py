"""Hermetic lifecycle coverage for repo-knowledge managed rules."""

from __future__ import annotations

import json
import socket
import subprocess
from datetime import datetime, timezone

import pytest

import dispatcher
import gh_capacity
import repo_knowledge


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    """These helper tests may only use private state and in-process work."""
    state = tmp_path / "state"
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(runtime))
    calls = []

    def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        pytest.fail("helper coverage attempted external process, provider, or network work")

    for name in ("run", "Popen"):
        monkeypatch.setattr(subprocess, name, forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(gh_capacity, "gh_run", forbidden)
    monkeypatch.setattr(dispatcher, "delegate", forbidden)
    monkeypatch.setattr(dispatcher, "offload", forbidden)
    yield
    assert calls == []


def _manifest() -> dict:
    return {
        "repo": "owner/repo",
        "section": "validation",
        "text": "Run the narrow test before merging.",
        "rule_id": "rule-1",
        "content_hash": "sha256:abc",
        "selector": {"task_types": ["implement"], "lanes": ["opener"]},
        "current_refs": [{"path": "README.md", "symbol": "check"}],
        "lifecycle": {"expires_at": "2027-01-01", "predecessor": None, "rollback": "remove"},
        "evidence_refs": ["issue#1"],
    }


def test_current_refs_reject_unsafe_and_stale_references(tmp_path) -> None:
    (tmp_path / "README.md").write_text("def check(): pass\n")
    result = repo_knowledge.validate_current_refs(
        tmp_path,
        [
            {"path": "README.md", "symbol": "check"},
            {"path": "../outside.md"},
            {"path": "README.md", "symbol": "missing"},
            {"unexpected": "shape"},
        ],
    )
    assert result["valid"] is False
    assert result["refs"] == [{"path": "README.md", "symbol": "check"}]
    assert result["errors"] == [
        "unsafe current path: ../outside.md",
        "stale current symbol: README.md:missing",
        "current_refs[3] must contain path and optional symbol",
    ]


def test_managed_rule_and_bundle_apply_preview_duplicate_and_removal(tmp_path) -> None:
    registry = tmp_path / "registry.json"
    manifest = _manifest()
    assert repo_knowledge.install_managed_rule(manifest, path=registry) == {
        "repo": "owner/repo",
        "section": "validation",
        "rule_id": "rule-1",
        "preview": True,
        "applied": False,
        "already_present": False,
    }
    applied = repo_knowledge.install_managed_rule(manifest, path=registry, apply=True)
    assert applied["applied"] is True
    duplicate = repo_knowledge.install_managed_rule(manifest, path=registry, apply=True)
    assert duplicate["already_present"] is True and duplicate["applied"] is False
    assert repo_knowledge.remove_managed_rule("rule-1", repo="owner/repo", path=registry) == {
        "repo": "owner/repo",
        "rule_id": "rule-1",
        "found": True,
        "removed": False,
        "preview": True,
    }
    assert (
        repo_knowledge.remove_managed_rule("rule-1", repo="owner/repo", path=registry, apply=True)[
            "removed"
        ]
        is True
    )
    stored_registry = json.loads(registry.read_text())
    assert all(
        item.get("rule_id") != "rule-1"
        for item in stored_registry["repos"]["owner/repo"]["validation"]
    )

    bundle = tmp_path / "bundle.json"
    assert repo_knowledge.update_capability_bundle(bundle, manifest, apply=True)["written"] is True
    stored = json.loads(bundle.read_text())
    assert stored["orchestrator_repo_playbook_rules"]["rule-1"]["repo"] == "owner/repo"
    assert repo_knowledge.update_capability_bundle(bundle, manifest)["changed"] is False
    assert (
        repo_knowledge.update_capability_bundle(bundle, manifest, remove=True, apply=True)[
            "written"
        ]
        is True
    )


def _install(tmp_path, *, expires_at, rule_id="rule-1", text="Run the narrow test before merging."):
    registry = tmp_path / "registry.json"
    manifest = _manifest()
    manifest["rule_id"] = rule_id
    manifest["text"] = text
    manifest["content_hash"] = f"sha256:{rule_id}"
    manifest["lifecycle"]["expires_at"] = expires_at
    result = repo_knowledge.install_managed_rule(manifest, path=registry, apply=True)
    assert result["applied"] is True
    return registry


def _add_permanent(registry):
    reg = repo_knowledge.load(registry)
    reg["repos"]["owner/repo"]["validation"].append("Permanent validation note.")
    repo_knowledge.save(reg, registry)


def test_managed_rule_expiry_prompt_injection_before_at_after(tmp_path) -> None:
    expiry = 1_700_000_000
    registry = _install(tmp_path, expires_at=expiry)
    _add_permanent(registry)
    text = "Run the narrow test before merging."
    before = repo_knowledge.append_context(
        "Base.",
        "owner/repo",
        task_type="implement",
        lane="opener",
        path=registry,
        now=expiry - 1,
    )
    assert text in before and "Permanent validation note." in before
    at = repo_knowledge.append_context(
        "Base.",
        "owner/repo",
        task_type="implement",
        lane="opener",
        path=registry,
        now=expiry,
    )
    assert text not in at and "Permanent validation note." in at
    after = repo_knowledge.append_context(
        "Base.",
        "owner/repo",
        task_type="implement",
        lane="opener",
        path=registry,
        now=expiry + 1,
    )
    assert text not in after and "Permanent validation note." in after


def test_managed_rule_expiry_context_for_before_at_after(tmp_path) -> None:
    expiry = 1_700_000_000
    registry = _install(tmp_path, expires_at=expiry)
    _add_permanent(registry)
    text = "Run the narrow test before merging."
    kwargs = {"task_type": "implement", "lane": "opener", "path": registry}
    assert text in repo_knowledge.context_for("owner/repo", now=expiry - 1, **kwargs)
    assert text not in repo_knowledge.context_for("owner/repo", now=expiry, **kwargs)
    after = repo_knowledge.context_for("owner/repo", now=expiry + 1, **kwargs)
    assert text not in after and "Permanent validation note." in after


def test_expired_managed_rule_omitted_from_export(tmp_path) -> None:
    now = 2_000
    registry = _install(tmp_path, expires_at=1_000, rule_id="rule-old", text="Expired export rule.")
    manifest = _manifest()
    manifest["rule_id"] = "rule-live"
    manifest["text"] = "Live export rule."
    manifest["content_hash"] = "sha256:live"
    manifest["lifecycle"]["expires_at"] = 3_000
    result = repo_knowledge.install_managed_rule(manifest, path=registry, apply=True)
    assert result["applied"] is True
    _add_permanent(registry)
    exported = repo_knowledge.export_agents_md("owner/repo", path=registry, now=now)
    assert "Expired export rule." not in exported
    assert "Live export rule." in exported
    assert "Permanent validation note." in exported


def test_expired_rule_removed_only_on_next_update_agents_md_expiry(tmp_path) -> None:
    expiry = 2_000
    registry = _install(
        tmp_path, expires_at=expiry, rule_id="rule-old", text="Expiring published rule."
    )
    live = _manifest()
    live["rule_id"] = "rule-live"
    live["text"] = "Live published rule."
    live["content_hash"] = "sha256:live"
    live["lifecycle"]["expires_at"] = 3_000
    assert repo_knowledge.install_managed_rule(live, path=registry, apply=True)["applied"] is True
    _add_permanent(registry)
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    published = repo_knowledge.update_agents_md(
        consumer, repo="owner/repo", path=registry, apply=True, now=expiry - 1
    )
    assert published["written"] is True
    on_disk = (consumer / "AGENTS.md").read_text()
    assert "Expiring published rule." in on_disk
    assert "Live published rule." in on_disk
    assert "Permanent validation note." in on_disk
    # Expiry alone does not rewrite an already-published export.
    assert "Expiring published rule." in (consumer / "AGENTS.md").read_text()
    refreshed = repo_knowledge.update_agents_md(
        consumer, repo="owner/repo", path=registry, apply=True, now=expiry
    )
    assert refreshed["written"] is True
    on_disk = (consumer / "AGENTS.md").read_text()
    assert "Expiring published rule." not in on_disk
    assert "Live published rule." in on_disk
    assert "Permanent validation note." in on_disk
    (consumer / "README.md").write_text("def check(): pass\n")
    status = repo_knowledge.validate_agents_md_export(
        consumer, repo="owner/repo", path=registry, now=expiry
    )
    assert status["current"] is True


@pytest.mark.parametrize("bad_expiry", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_expiry_fails_closed_without_aborting_rendering(tmp_path, bad_expiry) -> None:
    registry = _install(
        tmp_path, expires_at=bad_expiry, rule_id="rule-bad", text="Malformed expiry rule."
    )
    live = _manifest()
    live["rule_id"] = "rule-live"
    live["text"] = "Live export rule."
    live["content_hash"] = "sha256:live"
    live["lifecycle"]["expires_at"] = 3_000
    result = repo_knowledge.install_managed_rule(live, path=registry, apply=True)
    assert result["applied"] is True
    _add_permanent(registry)
    ctx = repo_knowledge.append_context(
        "Base.",
        "owner/repo",
        task_type="implement",
        lane="opener",
        path=registry,
        now=2_000,
    )
    assert "Malformed expiry rule." not in ctx
    assert "Live export rule." in ctx
    assert "Permanent validation note." in ctx
    exported = repo_knowledge.export_agents_md("owner/repo", path=registry, now=2_000)
    assert "Malformed expiry rule." not in exported
    assert "Live export rule." in exported
    assert "Permanent validation note." in exported


def test_present_null_expiry_fails_closed_but_missing_key_is_permanent(tmp_path) -> None:
    registry = _install(tmp_path, expires_at=None, rule_id="rule-null", text="Null expiry rule.")
    reg = repo_knowledge.load(registry)
    reg["repos"]["owner/repo"]["validation"].append({"text": "Keyless dict rule."})
    repo_knowledge.save(reg, registry)
    _add_permanent(registry)
    ctx = repo_knowledge.append_context(
        "Base.",
        "owner/repo",
        task_type="implement",
        lane="opener",
        path=registry,
        now=1_000,
    )
    assert "Null expiry rule." not in ctx
    assert "Keyless dict rule." in ctx
    assert "Permanent validation note." in ctx
    exported = repo_knowledge.export_agents_md("owner/repo", path=registry, now=1_000)
    assert "Null expiry rule." not in exported
    assert "Keyless dict rule." in exported
    assert "Permanent validation note." in exported


@pytest.mark.parametrize(
    "expires_at",
    [
        "2027-01-01",
        "2027-01-01T00:00:00",
        "2027-01-01T00:00:00Z",
        "2027-01-01T02:00:00+02:00",
    ],
)
def test_managed_rule_iso_expiry_before_at_after(tmp_path, expires_at) -> None:
    epoch = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
    registry = _install(tmp_path, expires_at=expires_at)
    text = "Run the narrow test before merging."
    before = repo_knowledge.append_context(
        "Base.",
        "owner/repo",
        task_type="implement",
        lane="opener",
        path=registry,
        now=epoch - 1,
    )
    assert text in before
    at = repo_knowledge.append_context(
        "Base.",
        "owner/repo",
        task_type="implement",
        lane="opener",
        path=registry,
        now=epoch,
    )
    assert text not in at
    after = repo_knowledge.append_context(
        "Base.",
        "owner/repo",
        task_type="implement",
        lane="opener",
        path=registry,
        now=epoch + 1,
    )
    assert text not in after


def test_managed_rule_expiry_uses_wall_clock_when_now_omitted(tmp_path, monkeypatch) -> None:
    fixed = 1_700_000_000
    registry = _install(tmp_path, expires_at=fixed + 10)
    text = "Run the narrow test before merging."
    monkeypatch.setattr(repo_knowledge.time, "time", lambda: fixed)
    assert text in repo_knowledge.append_context(
        "Base.", "owner/repo", task_type="implement", lane="opener", path=registry
    )
    assert text in repo_knowledge.export_agents_md("owner/repo", path=registry)
    monkeypatch.setattr(repo_knowledge.time, "time", lambda: fixed + 10)
    assert text not in repo_knowledge.append_context(
        "Base.", "owner/repo", task_type="implement", lane="opener", path=registry
    )
    assert text not in repo_knowledge.export_agents_md("owner/repo", path=registry)
