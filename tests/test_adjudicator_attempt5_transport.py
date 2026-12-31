"""Attempt-5 repairs (2026-12-10): prompt transport, the live prompt bound, two criteria shapes, binary.

Attempt 4 lost 3 certified cases to `Argument list too long: 'bash'` (the offload runs one `bash -lc`
string, so an argv prompt shares macOS ARG_MAX), refused 4 cases whose complete sources exceeded the
1 MiB bound, 2 whose criteria groups were split by a lead-in line, and 1 with a .gz file.
"""

from __future__ import annotations

import pytest

import adapters
import adjudicator_live as live
import adjudicator_retro as retro
import dispatcher


@pytest.mark.parametrize(
    "agent, size, data_only, expected",
    [
        ("codex", 1_000, False, "argv"),
        ("codex", dispatcher.ARGV_PROMPT_LIMIT_BYTES + 1, False, "stdin"),
        ("cursor", dispatcher.ARGV_PROMPT_LIMIT_BYTES + 1, False, "refuse"),
        ("claude", dispatcher.ARGV_PROMPT_LIMIT_BYTES + 1, False, "stdin"),
        ("agy", dispatcher.ARGV_PROMPT_LIMIT_BYTES + 1, False, "refuse"),
        ("muse", 3_000_000, False, "argv"),
        ("gemini", dispatcher.GEMINI_STREAM_PROMPT_THRESHOLD_BYTES + 1, False, "stdin"),
        ("claude", 10, True, "stdin"),
    ],
)
def test_prompt_transport(agent, size, data_only, expected):
    assert dispatcher.prompt_transport(agent, size, data_only=data_only) == expected


def test_argv_limit_leaves_room_under_arg_max():
    # macOS ARG_MAX is 1 MiB including the environment and the wrapper shell's own prelude.
    assert dispatcher.ARGV_PROMPT_LIMIT_BYTES <= 256 * 1024


def test_claude_reads_its_prompt_from_stdin_when_asked():
    # Attempt 5's first run (2026-12-10): with claude refused above the argv limit, 32 of 34 certified
    # cases failed on every backend (cursor refused, gemini quota-held, claude refused).
    stdin = adapters.build_command(
        "claude", "", "offload", transport="offload", prompt_via_stdin=True
    )
    argv = adapters.build_command("claude", "do it", "offload", transport="offload")
    assert stdin[:2] == ["claude", "-p"] and "" not in stdin and "do it" not in stdin
    assert argv[:3] == ["claude", "-p", "do it"]


def test_codex_reads_its_prompt_from_stdin_when_asked():
    stdin = adapters.build_command(
        "codex", "", "offload", transport="offload", prompt_via_stdin=True
    )
    argv = adapters.build_command("codex", "do it", "offload", transport="offload")
    assert stdin[-1] == "-" and "do it" not in stdin
    assert argv[-1] == "do it"


def test_offload_refuses_before_building_the_command():
    """Wiring pin: offload asks prompt_transport and returns on "refuse" before any argv exists.

    offload's earlier steps (capacity, storage context) start their own processes, so the pin is on
    the order of the two fragments; each needle is unique in the function.
    """
    import inspect

    source = inspect.getsource(dispatcher.offload)
    decide = "prompt_transport(" + "agent, prompt_bytes"
    refuse = "prompt_route == " + '"refuse"'
    build = "_offload_argv(" + "command_prompt)"
    assert source.count(decide) == 1 and source.count(refuse) == 1 and source.count(build) == 1
    assert source.index(decide) < source.index(refuse) < source.index(build)


def test_live_prompt_bound_exceeds_the_retrospective_one():
    assert live.LIVE_PROMPT_BYTE_LIMIT > retro.MAX_COLLECTION_SOURCE_BYTES


def test_lead_in_line_between_item_groups_is_a_label_not_an_end():
    body = (
        "## Acceptance Criteria\n\n- [ ] one\n- [ ] two\n\n"
        "Previously approved coverage retained from `o/r#abc`:\n\n- [ ] three\n\n"
        "Same contract as every round:\n1. four, then\n   continued\n\n"
        "A closing note that ends the list.\n"
    )
    assert retro._criterion_texts(body) == [
        "one",
        "two",
        "Previously approved coverage retained from `o/r#abc`: three",
        "Same contract as every round: four, then continued",
    ]


def test_prose_that_is_not_a_lead_in_still_refuses_resumed_items():
    body = "## Acceptance Criteria\n- [ ] one\n\nA note.\n\n- [ ] late item\n"
    with pytest.raises(ValueError, match="resume after prose"):
        retro._criterion_texts(body)


def test_binary_blob_is_bound_by_hash_without_a_complete_patch(tmp_path):
    import subprocess

    repo = tmp_path / "r"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-q")
    (repo / "log.gz").write_bytes(b"\x1f\x8b\x08\x00\xff\xfe")
    git("add", ".")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    strict, gaps = retro._collect_git_blob(repo, sha, "log.gz", 1_000)
    assert {"kind": "unsupported_source_encoding", "path": "log.gz"} in gaps
    record, gaps = retro._collect_git_blob(
        repo, sha, "log.gz", 1_000, omit_binary=True, binary_omit_paths=frozenset({"log.gz"})
    )
    assert gaps == [] and record["bytes_omitted"] == retro.OMITTED_BINARY
    assert "bytes_utf8" not in record and record["complete"] is True and record["sha256"]
