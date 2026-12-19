"""Production mutation specs for #1709 transport tests (one deliberate break per test name)."""

from __future__ import annotations

# Keys are pytest test function names (node id suffix after ::, without parametrization).
MUTATIONS_BY_TEST_NAME: dict[str, dict[str, str]] = {
    "test_prompt_transport": {
        "target": "src/dispatcher.py",
        "old": 'return "stdin" if agent in STDIN_PROMPT_AGENTS else "refuse"',
        "new": 'return "argv" if agent in STDIN_PROMPT_AGENTS else "refuse"',
    },
    "test_live_prompt_bound_exceeds_the_retrospective_one": {
        "target": "src/adjudicator_live.py",
        "old": "LIVE_PROMPT_BYTE_LIMIT = 3 * 1024 * 1024",
        "new": "LIVE_PROMPT_BYTE_LIMIT = 1 * 1024 * 1024",
    },
    "test_lead_in_line_between_item_groups_is_a_label_not_an_end": {
        "target": "src/adjudicator_retro.py",
        "old": '        elif criteria and blank and not closed and line.rstrip().endswith(":"):',
        "new": '        elif False and criteria and blank and not closed and line.rstrip().endswith(":"):',
    },
    "test_binary_blob_is_bound_by_hash_without_a_complete_patch": {
        "target": "src/adjudicator_retro.py",
        "old": '            record["bytes_omitted"] = OMITTED_NOT_UTF8 if omit_unreadable else OMITTED_BINARY',
        "new": '            record["bytes_omitted"] = OMITTED_NOT_UTF8 if omit_unreadable else "broken-binary-marker"',
    },
    "test_codex_reads_its_prompt_from_stdin_when_asked": {
        "target": "src/adapters.py",
        "old": '        return cmd + (["-"] if prompt_via_stdin and not prompt else [prompt])',
        "new": '        return cmd + (["not-stdin"] if prompt_via_stdin and not prompt else [prompt])',
    },
}
