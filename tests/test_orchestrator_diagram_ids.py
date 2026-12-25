"""Ensure every XML id in orchestrator-loop.svg is unique."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter

import paths

DIAGRAM_PATH = paths.REPO_ROOT / "orchestrator-loop.svg"
XML_ID_ATTR = "{http://www.w3.org/XML/1998/namespace}id"


def test_diagram_ids_are_unique() -> None:
    tree = ET.parse(DIAGRAM_PATH)
    ids: list[str] = []
    for element in tree.iter():
        for attr in ("id", XML_ID_ATTR):
            value = element.attrib.get(attr)
            if value is not None:
                ids.append(value)

    assert ids, f"{DIAGRAM_PATH} contains no elements with id attributes"
    duplicates = {element_id: count for element_id, count in Counter(ids).items() if count > 1}
    assert not duplicates, f"{DIAGRAM_PATH} contains duplicate id(s): {duplicates}"


def test_lane_hooks_desc_marks_thompson_hybrid_retirement_once() -> None:
    """Issue #1985: one ``lane-hooks`` desc; stale duplicate removed; retirement dated in metadata."""
    text = DIAGRAM_PATH.read_text(encoding="utf-8")
    open_tags = list(re.finditer(r'<desc id="lane-hooks">', text))
    assert len(open_tags) == 1, f"expected one lane-hooks desc, found {len(open_tags)}"
    start = open_tags[0].start()
    end = text.find("</desc>", start)
    assert end != -1
    body = text[start:end]
    assert "thompson-hybrid-routing was retired 2026-12-22" in body


def test_range_lane_opener_population_desc_removed_after_retirement() -> None:
    """Issue #1985: retired range-lane diagram metadata removed after the 2026-12-23 retirement."""
    text = DIAGRAM_PATH.read_text(encoding="utf-8")
    assert 'id="range-lane-opener-population"' not in text
