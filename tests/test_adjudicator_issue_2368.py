"""Regression tests for adversarial follow-up Orchestrator#2368 (PR #1709 panel findings)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import adjudicator_retro as retro


def test_colon_group_leadin_qualifies_every_item_in_the_group():
    body = (
        "## Acceptance Criteria\n\n- [ ] shared\n\n"
        "For existing records only:\n\n- [ ] first\n- [ ] second\n"
    )
    assert retro._criterion_texts(body) == [
        "shared",
        "For existing records only: first",
        "For existing records only: second",
    ]


def test_colon_group_leadin_does_not_carry_to_later_unlabeled_group():
    body = (
        "## Acceptance Criteria\n\n- [ ] a\n\n" "For existing records only:\n\n- [ ] b\n\n- [ ] c\n"
    )
    assert retro._criterion_texts(body) == [
        "a",
        "For existing records only: b",
        "c",
    ]


def test_colon_group_leadin_qualifies_the_following_criterion():
    body = (
        "## Acceptance Criteria\n\n- [ ] one\n\n"
        "For existing records only:\n\n- [ ] Preserve permissions\n"
    )
    assert retro._criterion_texts(body) == [
        "one",
        "For existing records only: Preserve permissions",
    ]


def test_non_utf8_text_fails_closed_without_complete_patch_binary_path(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "proof.txt").write_bytes(b"caf\xe9 sole acceptance artifact\n")
    git("add", ".")
    git("commit", "-qm", "latin-1 acceptance artifact")
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    case = {
        "case_id": "latin-1-artifact",
        "packet": {"disputed_finding": {"decision": {"evaluated_sha": sha}}},
        "collection_requirements": {
            "source_paths": ["proof.txt"],
            "acceptance": [
                {
                    "criterion": "artifact must be readable",
                    "location": "git-path:proof.txt",
                }
            ],
        },
    }
    result = retro.collect_case_evidence(
        case,
        repository=repo,
        omit_unreadable=False,
        omit_binary=True,
        binary_omit_paths=frozenset(),
    )
    assert result["complete"] is False
    assert {"kind": "unsupported_source_encoding", "path": "proof.txt"} in result["gaps"]
    artifact = result["acceptance_artifacts"][0]
    assert artifact.get("complete") is not True
    assert "bytes_utf8" not in artifact


def test_binary_path_set_from_diff_patch(tmp_path: Path):
    patch = {
        "text": (
            "diff --git a/log.gz b/log.gz\n"
            "new file mode 100644\n"
            "index 0000000..1111111\n"
            "Binary files /dev/null and b/log.gz differ\n"
        )
    }
    summary = [{"path": "log.gz"}]
    assert retro._diff_patch_binary_paths(patch, summary) == frozenset({"log.gz"})
