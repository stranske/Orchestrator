"""Tests for the 20-merge gemini second-reader trial (stranske/Orchestrator#2109)."""

from __future__ import annotations

import json
import subprocess

import pytest

import adversarial
import feedback

PR_HEAD = "a" * 40
MERGE_HEAD = "b" * 40


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    return tmp_path


class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.issues: list[dict] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        verb = cmd[1:3]
        if verb == ["issue", "list"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.issues), "")
        if verb == ["label", "list"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps([{"name": "priority:normal"}, {"name": "priority:high"}]),
                "",
            )
        if verb == ["issue", "create"]:
            number = 100 + len(self.issues) + 1
            self.issues.append(
                {
                    "number": number,
                    "title": cmd[cmd.index("--title") + 1],
                    "body": cmd[cmd.index("--body") + 1],
                }
            )
            return subprocess.CompletedProcess(
                cmd, 0, f"https://github.com/o/r/issues/{number}\n", ""
            )
        if verb == ["pr", "view"]:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"state": "MERGED", "closingIssuesReferences": []}), ""
            )
        raise AssertionError(f"unexpected gh command: {cmd}")

    @property
    def creates(self) -> int:
        return sum(cmd[1:3] == ["issue", "create"] for cmd in self.calls)


@pytest.mark.parametrize(
    ("codex_verdict", "gemini_verdict", "gemini_finding"),
    [
        ("PASS", "BLOCKED", "src/payments.py:42 missing idempotency key"),
        ("BLOCKED", "PASS", ""),
        ("PASS", "INCONCLUSIVE", ""),
        ("BLOCKED", "BLOCKED", "src/other.py:9 race condition"),
    ],
)
def test_gemini_reads_the_same_head_after_a_codex_verdict(
    isolated_env, codex_verdict, gemini_verdict, gemini_finding
):
    """A1: gemini receives the exact evaluated head/worktree and never changes the panel verdict."""
    worktree = "/private/review/merge-7"
    observed_calls: list[tuple[str, list[str], str]] = []
    codex_blockers = (
        [{"severity": "high", "finding": "src/auth.py:10 missing check", "confidence": 0.9}]
        if codex_verdict == "BLOCKED"
        else []
    )

    def review_fn(wt: str, seat: list[str], ctx: str) -> dict:
        observed_calls.append((wt, list(seat), ctx))
        if seat == ["codex"]:
            return {"verdict": codex_verdict, "blockers": codex_blockers}
        assert seat == ["gemini"]
        if gemini_verdict == "BLOCKED":
            return {
                "verdict": "BLOCKED",
                "blockers": [{"severity": "high", "finding": gemini_finding, "confidence": 0.85}],
            }
        return {"verdict": gemini_verdict, "blockers": []}

    out = adversarial.review_at_head(
        "o/r#7",
        PR_HEAD,
        checkout_head=MERGE_HEAD,
        reviewers=[adversarial.AUTO_REVIEWER],
        context="merged PR o/r#7",
        worktree=worktree,
        head_fn=lambda wt: MERGE_HEAD if wt == worktree else "",
        choose_fn=lambda _exclude: {"agent": "codex"},
        review_fn=review_fn,
    )

    # Panel verdict, Brain completion event, and panel artifact are untouched by gemini.
    assert out["status"] == "executed"
    assert out["verdict"] == codex_verdict
    assert out["reviewed_by"] == ["codex"]
    assert out["result"]["evaluated_head"] == MERGE_HEAD

    # Codex ran first, then gemini ran once on the exact same worktree and context.
    assert observed_calls == [
        (worktree, ["codex"], "merged PR o/r#7"),
        (worktree, ["gemini"], "merged PR o/r#7"),
    ]

    # Brain recorded exactly one completion event (codex's verdict), untouched by gemini.
    with feedback._conn() as conn:
        rows = conn.execute(
            "SELECT producer, event_type, status, payload_json FROM completion_events"
        ).fetchall()
    assert len(rows) == 1
    expected_status = "fail" if codex_verdict == "BLOCKED" else "pass"
    assert rows[0][2] == expected_status
    payload = json.loads(rows[0][3])
    assert payload["verification"]["adjudicated_verdict"] == codex_verdict
    assert payload["verification"]["verifier_ids"] == ["codex"]

    # Panel artifact holds codex's verdict and findings unchanged.
    key = out["key"]
    panel_artifact = json.loads(adversarial._panel_artifact_path(key).read_text(encoding="utf-8"))
    assert panel_artifact["result"]["verdict"] == codex_verdict
    assert panel_artifact["result"]["reviewed_by"] == ["codex"]

    # Second-reader record is stored separately under $ORCH_STATE_DIR/adversarial-second-reader/.
    second_path = isolated_env / "adversarial-second-reader" / f"{key.split(':')[-1]}.json"
    assert second_path.is_file()
    record = json.loads(second_path.read_text(encoding="utf-8"))
    assert record["target"] == "o/r#7"
    assert record["evaluated_head"] == MERGE_HEAD
    assert record["primary_verdict"] == codex_verdict
    assert record["second_verdict"] == gemini_verdict
    assert len(record["primary_findings"]) == len(codex_blockers)
    if gemini_verdict == "BLOCKED":
        assert len(record["second_findings"]) == 1
        assert record["second_findings"][0]["finding"] == gemini_finding
        assert "stands" not in record["second_findings"][0]
    else:
        assert record["second_findings"] == []


def test_second_reader_skips_when_gemini_wrote_the_change(isolated_env):
    seats: list[list[str]] = []

    def review_fn(wt: str, seat: list[str], ctx: str) -> dict:
        seats.append(list(seat))
        return {"verdict": "PASS", "blockers": []}

    out = adversarial.review_at_head(
        "o/r#8",
        PR_HEAD,
        checkout_head=MERGE_HEAD,
        reviewers=[adversarial.AUTO_REVIEWER],
        exclude={"gemini"},
        worktree="/private/review/merge-8",
        head_fn=lambda _wt: MERGE_HEAD,
        choose_fn=lambda _exclude: {"agent": "codex"},
        review_fn=review_fn,
    )
    assert out["verdict"] == "PASS"
    assert seats == [["codex"]]
    assert not (isolated_env / "adversarial-second-reader").exists()


def test_the_trial_stops_at_twenty_merges_read_by_both(isolated_env):
    """A2: the 21st selected merge starts no second read, and gemini failures do not count."""
    assert adversarial.SECOND_READER_LIMIT == 20
    gemini_runs: list[str] = []

    def run_merge(idx: int, *, gemini_mode: str = "PASS") -> dict:
        pr_sha = f"{idx:040x}"
        eval_sha = f"{(idx + 5000):040x}"

        def review_fn(wt: str, seat: list[str], ctx: str) -> dict:
            if seat == ["codex"]:
                return {"verdict": "PASS", "blockers": []}
            gemini_runs.append(eval_sha)
            if gemini_mode == "raise":
                raise RuntimeError("gemini quota exhausted")
            if gemini_mode == "inconclusive":
                return {"verdict": adversarial.INCONCLUSIVE, "blockers": []}
            return {"verdict": gemini_mode, "blockers": []}

        return adversarial.review_at_head(
            f"o/r#{idx}",
            pr_sha,
            checkout_head=eval_sha,
            reviewers=[adversarial.AUTO_REVIEWER],
            worktree=f"/wt/{idx}",
            head_fn=lambda _wt: eval_sha,
            choose_fn=lambda _exclude: {"agent": "codex"},
            review_fn=review_fn,
        )

    # First 10 merges read conclusively by both.
    for idx in range(1, 11):
        assert run_merge(idx, gemini_mode="PASS")["verdict"] == "PASS"
    assert adversarial.second_reader_status()["both_conclusive"] == 10

    # Two gemini failures (an exception and an INCONCLUSIVE verdict) must NOT consume any of the 20.
    assert run_merge(101, gemini_mode="raise")["verdict"] == "PASS"
    assert run_merge(102, gemini_mode="inconclusive")["verdict"] == "PASS"
    assert adversarial.second_reader_status()["both_conclusive"] == 10

    # Next 10 merges reach 20 read conclusively by both.
    for idx in range(11, 21):
        assert run_merge(idx, gemini_mode="PASS")["verdict"] == "PASS"
    assert adversarial.second_reader_status()["both_conclusive"] == 20
    runs_at_twenty = len(gemini_runs)
    assert runs_at_twenty == 22  # 20 conclusive + 2 failures

    # 21st selected merge starts NO second read.
    twenty_first = run_merge(21, gemini_mode="PASS")
    assert twenty_first["status"] == "executed"
    assert twenty_first["verdict"] == "PASS"
    assert len(gemini_runs) == runs_at_twenty
    assert not adversarial._second_reader_record_path(twenty_first["key"]).exists()


def test_status_line_tells_zero_from_unreadable(isolated_env, capsys):
    """A3: zero and unreadable must print differently."""
    # Measured zero (absent folder).
    rc_zero = adversarial.main(["second-reader-status"])
    zero_line = capsys.readouterr().out.strip()
    assert rc_zero == 0
    assert zero_line == (
        "second reader: 0 of 20 merges read by both; "
        "gemini findings codex did not name: 0; judged: 0; stand: 0"
    )
    assert "\n" not in zero_line

    # Unreadable: corrupt JSON inside adversarial-second-reader/.
    store = isolated_env / "adversarial-second-reader"
    store.mkdir(parents=True, exist_ok=True)
    bad_file = store / "corrupt.json"
    bad_file.write_text("{not valid json", encoding="utf-8")

    rc_corrupt = adversarial.main(["second-reader-status"])
    corrupt_line = capsys.readouterr().out.strip()
    assert rc_corrupt == 2
    assert corrupt_line != zero_line
    assert "unreadable" in corrupt_line.lower()
    assert "0 of 20" not in corrupt_line
    assert "\n" not in corrupt_line

    # Unreadable: store path is a regular file instead of a directory.
    bad_file.unlink()
    store.rmdir()
    store.write_text("not a dir", encoding="utf-8")
    rc_not_dir = adversarial.main(["second-reader-status"])
    not_dir_line = capsys.readouterr().out.strip()
    assert rc_not_dir == 2
    assert not_dir_line != zero_line
    assert "unreadable" in not_dir_line.lower()


def test_second_reader_followup_files_novel_high_finding_and_skips_codex_duplicate(
    isolated_env,
):
    """T4: file high-severity gemini findings via file_followup, skip same file+defect as codex."""
    gh = FakeGitHub()

    def run_and_followup(
        target: str,
        pr_head: str,
        eval_head: str,
        codex_outcome: dict,
        gemini_outcome: dict,
    ) -> tuple[dict, dict | None]:
        def review_fn(wt: str, seat: list[str], ctx: str) -> dict:
            return codex_outcome if seat == ["codex"] else gemini_outcome

        out = adversarial.review_at_head(
            target,
            pr_head,
            checkout_head=eval_head,
            reviewers=[adversarial.AUTO_REVIEWER],
            worktree="/wt",
            head_fn=lambda _wt: eval_head,
            choose_fn=lambda _exclude: {"agent": "codex"},
            review_fn=review_fn,
        )
        followup = adversarial.file_second_reader_followup(target, pr_head, out, gh=gh)
        return out, followup

    # Case 1: Codex filed a defect in src/auth.py; gemini names the SAME file and defect -> skip.
    _, dup_result = run_and_followup(
        "o/r#31",
        "1" * 40,
        "2" * 40,
        {
            "verdict": "BLOCKED",
            "blockers": [
                {
                    "severity": "high",
                    "finding": "src/auth.py:42 missing permission check on admin endpoint",
                    "confidence": 0.9,
                }
            ],
        },
        {
            "verdict": "BLOCKED",
            "blockers": [
                {
                    "severity": "high",
                    "finding": "src/auth.py:45 missing permission check on admin endpoint",
                    "confidence": 0.8,
                }
            ],
        },
    )
    assert dup_result is not None and dup_result["filed"] is False
    assert "duplicate" in dup_result["reason"]
    assert gh.creates == 0

    # Case 2: Codex filed a defect in src/auth.py; gemini finds a DIFFERENT defect in src/auth.py -> file!
    _, novel_result = run_and_followup(
        "o/r#32",
        "3" * 40,
        "4" * 40,
        {
            "verdict": "BLOCKED",
            "blockers": [
                {
                    "severity": "high",
                    "finding": "src/auth.py:42 missing permission check on admin endpoint",
                    "confidence": 0.9,
                }
            ],
        },
        {
            "verdict": "BLOCKED",
            "blockers": [
                {
                    "severity": "high",
                    "finding": "src/auth.py:190 token signature is compared non-constant-time",
                    "confidence": 0.85,
                }
            ],
        },
    )
    assert novel_result is not None and novel_result["filed"] is True
    assert gh.creates == 1
    created = gh.issues[0]
    assert "second-reader" in created["title"].lower()
    assert "<!-- adversarial-second-reader:" in created["body"]
    assert "second reader" in created["body"].lower()
    assert "token signature" in created["body"]

    # Case 3: Codex PASSED; gemini names a medium-severity finding -> do NOT file.
    _, med_result = run_and_followup(
        "o/r#33",
        "5" * 40,
        "6" * 40,
        {"verdict": "PASS", "blockers": []},
        {
            "verdict": "PASS",
            "findings": [
                {"severity": "medium", "finding": "src/ui.py:12 minor warning", "confidence": 0.6}
            ],
        },
    )
    assert med_result is not None and med_result["filed"] is False
    assert gh.creates == 1


def test_judge_command_records_stands_with_reason_and_updates_status(isolated_env, capsys):
    """T5 + T6: stored findings carry stands (true/false/absent) set via CLI with one-line reason."""

    def review_fn(wt: str, seat: list[str], ctx: str) -> dict:
        if seat == ["codex"]:
            return {"verdict": "PASS", "blockers": []}
        return {
            "verdict": "BLOCKED",
            "blockers": [
                {
                    "severity": "high",
                    "finding": "src/billing.py:88 charges twice on retry",
                    "confidence": 0.95,
                }
            ],
        }

    out = adversarial.review_at_head(
        "o/r#44",
        PR_HEAD,
        checkout_head=MERGE_HEAD,
        reviewers=[adversarial.AUTO_REVIEWER],
        worktree="/wt/44",
        head_fn=lambda _wt: MERGE_HEAD,
        choose_fn=lambda _exclude: {"agent": "codex"},
        review_fn=review_fn,
    )

    # Before judging: stands is absent, status shows K=1, J=0, S=0.
    record_path = adversarial._second_reader_record_path(out["key"])
    before_doc = json.loads(record_path.read_text(encoding="utf-8"))
    assert "stands" not in before_doc["second_findings"][0]

    assert adversarial.main(["second-reader-status"]) == 0
    assert capsys.readouterr().out.strip() == (
        "second reader: 1 of 20 merges read by both; "
        "gemini findings codex did not name: 1; judged: 0; stand: 0"
    )

    # Multi-line reason is refused.
    assert (
        adversarial.main(
            [
                "second-reader-judge",
                "--target",
                "o/r#44",
                "--stands",
                "true",
                "--reason",
                "line one\nline two",
            ]
        )
        == 2
    )
    capsys.readouterr()

    # Valid one-line reason sets stands=true and updates J=1, S=1.
    assert (
        adversarial.main(
            [
                "second-reader-judge",
                "--key",
                out["key"],
                "--stands",
                "true",
                "--reason",
                "reproduced double charge on retry in unit test",
            ]
        )
        == 0
    )
    capsys.readouterr()
    after_doc = json.loads(record_path.read_text(encoding="utf-8"))
    finding = after_doc["second_findings"][0]
    assert finding["stands"] is True
    assert finding["reason"] == "reproduced double charge on retry in unit test"

    assert adversarial.main(["second-reader-status"]) == 0
    assert capsys.readouterr().out.strip() == (
        "second reader: 1 of 20 merges read by both; "
        "gemini findings codex did not name: 1; judged: 1; stand: 1"
    )

    # Setting stands=false updates S=0 while keeping J=1.
    assert (
        adversarial.main(
            [
                "second-reader-judge",
                "--target",
                "o/r#44",
                "--stands",
                "false",
                "--reason",
                "caller deduplicates by request id before billing",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert adversarial.main(["second-reader-status"]) == 0
    assert capsys.readouterr().out.strip() == (
        "second reader: 1 of 20 merges read by both; "
        "gemini findings codex did not name: 1; judged: 1; stand: 0"
    )


def test_second_reader_skips_non_codex_primary_and_discards_dirty_tree(isolated_env):
    seats: list[list[str]] = []

    def claude_review(wt: str, seat: list[str], ctx: str) -> dict:
        seats.append(list(seat))
        return {"verdict": "PASS", "blockers": []}

    out = adversarial.review_at_head(
        "o/r#50",
        PR_HEAD,
        checkout_head=MERGE_HEAD,
        reviewers=[adversarial.AUTO_REVIEWER],
        worktree="/wt/50",
        head_fn=lambda _wt: MERGE_HEAD,
        choose_fn=lambda _exclude: {"agent": "claude"},
        review_fn=claude_review,
    )
    assert out["reviewed_by"] == ["claude"]
    assert seats == [["claude"]]
    assert not (isolated_env / "adversarial-second-reader").exists()

    # If gemini mutates the worktree, the tree is restored, gemini's verdict is discarded,
    # codex's verdict stands, and the merge does not count toward the 20.
    state = {"dirty": ""}
    restored: list[str] = []

    def mutating_review(wt: str, seat: list[str], ctx: str) -> dict:
        if seat == ["codex"]:
            return {"verdict": "PASS", "blockers": []}
        state["dirty"] = "M src/oops.py"
        return {
            "verdict": "BLOCKED",
            "blockers": [{"severity": "high", "finding": "src/oops.py:1 mutated"}],
        }

    def restore_fn(wt: str, sha: str) -> None:
        restored.append(sha)
        state["dirty"] = ""

    mutated = adversarial.review_at_head(
        "o/r#51",
        PR_HEAD,
        checkout_head=MERGE_HEAD,
        reviewers=[adversarial.AUTO_REVIEWER],
        worktree="/wt/51",
        head_fn=lambda _wt: MERGE_HEAD,
        state_fn=lambda _wt: {"head": MERGE_HEAD, "dirty": state["dirty"]},
        restore_fn=restore_fn,
        choose_fn=lambda _exclude: {"agent": "codex"},
        review_fn=mutating_review,
    )
    assert mutated["verdict"] == "PASS"
    assert restored == [MERGE_HEAD]
    assert adversarial.second_reader_status()["both_conclusive"] == 0


def test_review_cli_followup_files_second_reader_finding(isolated_env, monkeypatch, capsys):
    gh = FakeGitHub()

    def review_fn(wt: str, seat: list[str], ctx: str) -> dict:
        if seat == ["codex"]:
            return {"verdict": "PASS", "blockers": []}
        return {
            "verdict": "BLOCKED",
            "blockers": [
                {
                    "severity": "high",
                    "finding": "src/api.py:77 unvalidated redirect target",
                    "confidence": 0.9,
                }
            ],
        }

    orig_review_at_head = adversarial.review_at_head
    orig_file_followup = adversarial.file_followup

    monkeypatch.setattr(
        adversarial,
        "review_at_head",
        lambda target, head, **kw: orig_review_at_head(
            target,
            head,
            checkout_head=kw.get("checkout_head"),
            reviewers=kw.get("reviewers"),
            context=kw.get("context", ""),
            worktree="/wt/cli",
            head_fn=lambda _wt: kw.get("checkout_head") or head,
            choose_fn=lambda _ex: {"agent": "codex"},
            review_fn=review_fn,
        ),
    )
    monkeypatch.setattr(
        adversarial,
        "file_followup",
        lambda target, head, outcome, **kw: orig_file_followup(
            target, head, outcome, gh=gh, **{k: v for k, v in kw.items() if k != "gh"}
        ),
    )

    rc = adversarial.main(
        [
            "review",
            "--target",
            "o/r#60",
            "--head",
            PR_HEAD,
            "--checkout-head",
            MERGE_HEAD,
            "--followup",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "PASS"
    assert payload["followup"]["filed"] is False
    assert payload["second_reader_followup"]["filed"] is True
    assert gh.creates == 1
    assert "second-reader" in gh.issues[0]["title"].lower()
