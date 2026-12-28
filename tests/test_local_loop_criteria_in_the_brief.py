"""Keep plain-text issue sections visible without making them checklist items."""

import local_loop as ll


def test_criteria_written_as_plain_bullets_are_in_the_brief_and_not_in_the_open_count():
    criterion = "- run tests/test_f.py::test_f"
    body = f"## Tasks\n- [ ] a\n\n## Acceptance Criteria\n{criterion}\n"
    prompt = ll.build_prompt(
        {"target": "o/r#1", "rounds": []}, {"number": 1}, {"body": body}, "start", [], None
    )

    assert "\n### Acceptance Criteria\n" in prompt
    assert f"\n{criterion}\n" in prompt
    assert "\n**Progress:** 0/1 tasks complete, 1 remaining\n" in prompt
    updated_body, ticked = ll.tick(body, {"T1", "A1"})
    assert ticked == ["T1"]
    assert updated_body == body.replace("- [ ] a", "- [x] a")


def test_plain_section_text_is_limited_to_3000_characters_per_section():
    tasks = "t" * 3000
    criteria = "c" * 3000
    body = (
        f"## Tasks\n\n{tasks} extra task text\n\n"
        f"## Acceptance Criteria\n{criteria} extra criteria\n"
    )
    prompt = ll.build_prompt(
        {"target": "o/r#1", "rounds": []}, {"number": 1}, {"body": body}, "start", [], None
    )

    assert f"\n### Tasks\n{tasks}\n\n### Acceptance Criteria\n{criteria}\n---\n" in prompt
